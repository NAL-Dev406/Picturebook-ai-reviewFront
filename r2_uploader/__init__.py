"""浏览器直传 R2 的上传组件：文件不经过服务器，大视频也不占服务器内存。"""
from pathlib import Path
import streamlit.components.v1 as components

r2_uploader = components.declare_component("r2_uploader", path=str(Path(__file__).resolve().parent))
