"""Identidade visual e elementos pequenos do painel."""

from base64 import b64encode
from html import escape
from pathlib import Path

import streamlit as st

ASSETS = Path(__file__).parent


def header(name: str, handle: str) -> None:
    css = (ASSETS / "panel.css").read_text(encoding="utf-8")
    logo = b64encode((ASSETS / "cadim-logo.svg").read_bytes()).decode("ascii")
    st.html(
        f'<style>{css}</style><header class="cadim-brand">'
        f'<img src="data:image/svg+xml;base64,{logo}" alt="" width="48" height="48">'
        f'<div><h1>{escape(name)}</h1><p>{escape(handle)}</p></div></header>'
    )


def badge(text: str, tone: str = "") -> str:
    return f'<span class="cadim-status {escape(tone)}">{escape(text)}</span>'


def empty(text: str) -> None:
    st.html(f'<div class="cadim-empty">{escape(text)}</div>')
