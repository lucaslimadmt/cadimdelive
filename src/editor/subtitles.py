"""Sobreposição ASS para o gancho e a assinatura do editor legado."""

import os
import re
from pathlib import Path
from textwrap import wrap

from src.intelligence.chief_editor import EditDecision
from src.utils.config import BrandConfig


def _font_family(configured: str) -> tuple[str, int]:
    family = re.sub(r"[,{}\\\r\n]", "", configured).strip()
    if os.name == "nt":
        import winreg

        registry_key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
        installed: set[str] = set()
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, registry_key) as key:
                    installed.update(
                        winreg.EnumValue(key, index)[0].split(" (")[0].casefold()
                        for index in range(winreg.QueryInfoKey(key)[1])
                    )
            except OSError:
                continue
        if family.casefold() in installed:
            return family, 800 if family.casefold().endswith("extrabold") else 700
        if family.casefold() == "montserrat extrabold" and "montserrat" in installed:
            return "Montserrat", 800
        return "Arial", 700
    return family or "DejaVu Sans", 800


def _color(hex_color: str) -> str:
    red, green, blue = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    return f"&H{blue}{green}{red}&"


def _escape(text: str) -> str:
    # Evita interpretar texto vindo de ASR ou LLM como comandos ASS.
    return " ".join(text.split()).translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))


def _timestamp(centiseconds: int) -> str:
    seconds, fraction = divmod(centiseconds, 100)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour}:{minute:02d}:{second:02d}.{fraction:02d}"


def _dialogue(start: int, end: int, style: str, text: str, *, layer: int = 0) -> str:
    return f"Dialogue: {layer},{_timestamp(start)},{_timestamp(end)},{style},,0,0,0,,{text}"


def write_brand_overlay(path: Path, decision: EditDecision, brand: BrandConfig) -> int:
    font, weight = _font_family(brand.font_family)
    main, accent, dark = map(_color, (brand.primary_text_color, brand.highlight_color, brand.banner_bg_color))
    lines = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Hook,{font},60,{main},{accent},{dark},{dark},-1,0,0,0,100,100,0,0,1,2,0,8,90,90,30,1",
        f"Style: Signature,{font},35,{main},{accent},{dark},{dark},-1,0,0,0,100,100,0,0,1,2,0,8,90,90,30,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    start, end = decision.start_offset, decision.end_offset
    total = round((end - start) * 100)
    hook_lines = wrap(_escape(decision.hook_text), width=26)
    hook_size = 58 if len(hook_lines) <= 2 else 45
    hook = r"\N".join(hook_lines)
    lines.append(_dialogue(0, total, "Hook", rf"{{\pos(540,105)\b{weight}\fs{hook_size}}}{hook}", layer=2))
    signature = _escape(brand.handle)
    lines.append(_dialogue(0, total, "Signature", rf"{{\pos(504,1610)\alpha&H36&}}{signature}", layer=2))

    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return 28 + max(1, len(hook_lines)) * (hook_size + 7)
