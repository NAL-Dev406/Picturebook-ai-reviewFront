import streamlit as st
import boto3
import os
import time
import io
import re
import zipfile
from urllib.parse import quote
from botocore.config import Config
from r2_uploader import r2_uploader

PREFIX = "temp_text_works/"
MAX_FILES = 500                       # 单次最多文件数
MAX_SINGLE_SIZE = 500 * 1024 * 1024   # 单个文件上限 500MB
MAX_ZIP_FILE_SIZE = 50 * 1024 * 1024  # 超过 50MB 的文件不进 ZIP（打包要占用服务器内存），请单独下载
MAX_ZIP_PACK_SIZE = 100 * 1024 * 1024 # 每个 ZIP 包的原始文件总量上限，超出则分成多个包
PAGE_SIZE = 50                        # 文件列表每页显示数量

PART_SIZE = 16 * 1024 * 1024          # 超过此大小的文件切成 16MB 的块并行上传
URL_EXPIRES = 6 * 3600                # 上传链接有效期

# --- 校验文件清单并签发上传链接：小文件一个链接，大文件每块一个链接 ---
# plans 保存在当前会话里，续传时沿用同一个上传任务
def sign_uploads(r2_client, bucket_name, request, plans):
    files = request["files"]
    if not files or len(files) > MAX_FILES:
        return {"error": f"单次最多上传 {MAX_FILES} 个文件。"}
    if any(not 0 <= int(f["size"]) <= MAX_SINGLE_SIZE for f in files):
        return {"error": "有文件超过 500MB 限制。"}

    urls = {}
    for idx, f in enumerate(files):
        size, token = int(f["size"]), str(f["token"])
        plan = plans.get(token)
        if not plan or plan["size"] != size:
            name = re.sub(r"[/\\\x00-\x1f]", "_", str(f["name"]))
            # 带序号，避免同批同名文件互相覆盖
            plan = {"key": f"{PREFIX}{int(time.time())}-{idx + 1}_{name}", "size": size, "upload_id": None}
            if size > PART_SIZE:
                plan["upload_id"] = r2_client.create_multipart_upload(Bucket=bucket_name, Key=plan["key"])["UploadId"]
            plans[token] = plan
        # 大小写入签名，不能超传
        params = {'Bucket': bucket_name, 'Key': plan["key"]}
        if plan["upload_id"]:
            urls[token] = [
                r2_client.generate_presigned_url('upload_part', ExpiresIn=URL_EXPIRES, Params={
                    **params, 'UploadId': plan["upload_id"], 'PartNumber': n + 1,
                    'ContentLength': min(PART_SIZE, size - n * PART_SIZE)})
                for n in range((size - 1) // PART_SIZE + 1)
            ]
        else:
            urls[token] = [r2_client.generate_presigned_url(
                'put_object', ExpiresIn=URL_EXPIRES, Params={**params, 'ContentLength': size})]
    return {"urls": urls, "part_size": PART_SIZE}

# --- 所有块传完后，通知 R2 合并成一个文件；可重复调用 ---
def complete_uploads(r2_client, bucket_name, request, plans):
    completed, failed = [], {}
    for token in request["tokens"]:
        plan = plans.get(token)
        if not plan:
            failed[token] = "会话已断开，请重新选择文件上传"
            continue
        if not plan.get("completed"):
            target = {'Bucket': bucket_name, 'Key': plan["key"]}
            try:
                parts = []
                for page in r2_client.get_paginator("list_parts").paginate(UploadId=plan["upload_id"], **target):
                    parts.extend({'PartNumber': p['PartNumber'], 'ETag': p['ETag']} for p in page.get('Parts', []))
                if len(parts) != (plan["size"] - 1) // PART_SIZE + 1:
                    raise RuntimeError("文件块不完整")
                r2_client.complete_multipart_upload(
                    UploadId=plan["upload_id"], MultipartUpload={'Parts': parts}, **target)
            except Exception as e:
                # 可能上一次其实已合并成功，以云端文件是否完整为准
                try:
                    merged = r2_client.head_object(**target)["ContentLength"] == plan["size"]
                except Exception:
                    merged = False
                if not merged:
                    failed[token] = f"合并失败: {e}"
                    continue
            plan["completed"] = True
        completed.append(token)
    return {"completed": completed, "failed": failed}

# --- 列出全部云端文件（R2 每次最多返回 1000 个，需翻页），新文件在前 ---
def list_files(r2_client, bucket_name):
    files = []
    for page in r2_client.get_paginator("list_objects_v2").paginate(Bucket=bucket_name, Prefix=PREFIX):
        files.extend(f for f in page.get("Contents", []) if f["Key"] != PREFIX)
    return sorted(files, key=lambda f: f["LastModified"], reverse=True)

# --- 把文件分成若干个 ZIP 包，每包不超过 MAX_ZIP_PACK_SIZE ---
def split_packs(files):
    packs, size = [], 0
    for f in files:
        if not packs or size + f["Size"] > MAX_ZIP_PACK_SIZE:
            packs.append([])
            size = 0
        packs[-1].append(f)
        size += f["Size"]
    return packs

# --- 初始化 R2 连接 (只用 R2) ---
@st.cache_resource
def init_r2():
    return boto3.client(
        "s3",
        endpoint_url=f"https://{os.getenv('R2_ACCOUNT_ID')}.r2.cloudflarestorage.com",
        aws_access_key_id=os.getenv('R2_ACCESS_KEY_ID'),
        aws_secret_access_key=os.getenv('R2_SECRET_ACCESS_KEY'),
        config=Config(signature_version="s3v4", request_checksum_calculation="when_required")
    )

# --- 预签名下载链接：任何类型都直接下载（不在浏览器里打开），并还原原文件名 ---
def get_download_url(r2_client, bucket_name, file_key):
    original_name = re.sub(r"^\d{10}(-\d+)?_", "", file_key.replace(PREFIX, "", 1))
    return r2_client.generate_presigned_url(
        'get_object',
        Params={
            'Bucket': bucket_name,
            'Key': file_key,
            'ResponseContentDisposition': f"attachment; filename*=UTF-8''{quote(original_name, safe='')}",
        },
        ExpiresIn=3600
    )

# --- 转义文件名中的 Markdown 特殊字符，避免列表里的链接失效 ---
def escape_markdown(text):
    return re.sub(r"([\\`*_{}\[\]()<>#$~|:])", r"\\\1", text)

def main():
    st.set_page_config(page_title="临时文件收发站", layout="wide")
    st.title("📥 临时文件收发站")
    
    r2_client = init_r2()
    bucket_name = os.getenv('R2_BUCKET_NAME')
    
    tab_upload, tab_download = st.tabs(["📤 选手上传区", "⬇️ 后台下载区(需密码)"])
    
  # === 1. 选手上传区 ===
    with tab_upload:
        st.info("支持各种类型的文件，包括视频。单次最多 500 个文件，单个文件不超过 500MB。")

        response = st.session_state.get("upload_response")
        request = r2_uploader(
            max_files=MAX_FILES, max_size=MAX_SINGLE_SIZE, response=response, key="r2_uploader", default=None
        )
        # 处理组件发来的请求（签发链接 / 合并文件块），再把结果交回组件
        if request and (not response or response["id"] != request["id"]):
            plans = st.session_state.setdefault("upload_plans", {})
            handler = complete_uploads if request["action"] == "complete" else sign_uploads
            try:
                result = handler(r2_client, bucket_name, request, plans)
            except Exception as e:
                result = {"error": f"无法准备上传: {e}"}
            st.session_state["upload_response"] = {"id": request["id"], "action": request["action"], **result}
            st.rerun()

   # === 2. 后台下载与管理区 ===
    with tab_download:
        pwd = st.text_input("请输入管理员密码以查看和管理文件", type="password")
        if pwd == os.getenv("REVIEWER_PASSWORD"):
            st.divider()
            
            # --- 顶层操作区：分设三个操作列 ---
            col_action1, col_action2, col_action3 = st.columns([1, 2, 2])
            
            with col_action1:
                if st.button("🔄 刷新云端列表", use_container_width=True):
                    st.rerun()
            
            try:
                all_files = list_files(r2_client, bucket_name)
            except Exception as e:
                st.error(f"读取云端文件列表失败: {e}")
                st.stop()

            with col_action2:
                # 打包下载：50MB 以上的文件不打包，其余按每包 100MB 分包
                packs = split_packs([f for f in all_files if f['Size'] <= MAX_ZIP_FILE_SIZE])
                skipped = sum(f['Size'] > MAX_ZIP_FILE_SIZE for f in all_files)
                pack_no = 0
                if len(packs) > 1:
                    pack_no = st.selectbox(
                        f"文件较多，已分成 {len(packs)} 个包", range(len(packs)),
                        format_func=lambda i: f"第 {i + 1} 包（{len(packs[i])} 个文件）"
                    )
                if skipped:
                    st.caption(f"有 {skipped} 个超过 50MB 的文件不打包，请在下方列表中逐个下载。")
                if st.button("📦 打包下载 (ZIP)", type="primary", use_container_width=True, disabled=not packs):
                    with st.spinner("正在从云端拉取文件并生成压缩包，请稍候..."):
                        try:
                            zip_buffer = io.BytesIO()
                            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
                                for file in packs[pack_no]:
                                    obj = r2_client.get_object(Bucket=bucket_name, Key=file['Key'])
                                    zip_file.writestr(file['Key'].replace(PREFIX, "", 1), obj['Body'].read())
                            zip_buffer.seek(0)
                            zip_name = f"NAL_文件打包_{int(time.time())}_{pack_no + 1}.zip"
                            st.success("✅ 打包完成！请点击下方按钮保存到本地。")
                            st.download_button(
                                label=f"⬇️ 下载 {zip_name}", data=zip_buffer, file_name=zip_name,
                                mime="application/zip", use_container_width=True
                            )
                        except Exception as e:
                            st.error(f"打包失败: {e}")

            with col_action3:
                # 危险操作区：一键清空所有文件
                with st.expander("🚨 危险操作区：清空所有文件"):
                    st.warning("此操作将永久删除 R2 存储桶中该目录下的所有文件，且不可恢复！ZIP 不包含 50MB 以上的文件，请先逐个下载这些文件。")
                    confirm_delete_all = st.checkbox("我已确认文件已安全备份，同意清空")
                    
                    if confirm_delete_all and st.button("🗑️ 确认全部清空", type="primary"):
                        with st.spinner("正在批量删除文件..."):
                            try:
                                keys = [{'Key': f['Key']} for f in list_files(r2_client, bucket_name)]
                                if keys:
                                    errors = []
                                    for i in range(0, len(keys), 1000):  # R2 每次最多删除 1000 个
                                        result = r2_client.delete_objects(Bucket=bucket_name, Delete={'Objects': keys[i:i + 1000]})
                                        errors += result.get('Errors', [])
                                    if errors:
                                        raise RuntimeError(f"有 {len(errors)} 个文件未能删除")
                                    st.success("✅ 所有临时文件已成功清空！")
                                    time.sleep(1)
                                    st.rerun()
                                else:
                                    st.info("云端本来就是空的。")
                            except Exception as e:
                                st.error(f"清空失败: {e}")

            st.markdown("### 📂 当前云端文件")
            try:
                valid_files = all_files

                if not valid_files:
                    st.info("🎉 当前云端暂无文件。")
                else:
                    st.write(f"共找到 **{len(valid_files)}** 个文件：")
                    
                    page_count = (len(valid_files) - 1) // PAGE_SIZE + 1
                    page_no = 1
                    if page_count > 1:
                        page_no = st.selectbox("页码", range(1, page_count + 1), format_func=lambda i: f"第 {i} / {page_count} 页")

                    for file in valid_files[(page_no - 1) * PAGE_SIZE:page_no * PAGE_SIZE]:
                        file_key = file['Key']
                        display_name = file_key.replace(PREFIX, "", 1)
                        file_size_mb = file['Size'] / (1024 * 1024)
                        download_url = get_download_url(r2_client, bucket_name, file_key)
                        
                        with st.container():
                            col_file, col_btn = st.columns([5, 1])
                            with col_file:
                                st.markdown(f"📄 [{escape_markdown(display_name)}]({download_url})  `({file_size_mb:.2f} MB)`")
                            with col_btn:
                                if st.button("🗑️ 删除", key=f"del_{file_key}", use_container_width=True):
                                    try:
                                        r2_client.delete_object(Bucket=bucket_name, Key=file_key)
                                        st.toast(f"已成功删除 {display_name}")
                                        time.sleep(0.5)
                                        st.rerun()
                                    except Exception as e:
                                        st.error(f"删除 {display_name} 失败: {e}")
                            st.divider()
            except Exception as e:
                st.error(f"读取云端文件列表失败: {e}")

if __name__ == "__main__":
    main()
