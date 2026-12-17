#!/usr/bin/env python3
"""
Bold Text Converter
Converts **text** to HTML <strong> or PDF <b> formatting
"""

import re


def convert_bold_to_html(text: str) -> str:
    """
    Convert **bold text** to <strong>bold text</strong>
    
    Args:
        text: Text with **bold** markdown syntax
    
    Returns:
        HTML text with <strong> tags
    """
    if not text:
        return text
    
    return re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)


def convert_bold_for_reportlab(text: str) -> str:
    """
    Convert **bold** to <b>bold</b> for ReportLab PDF
    
    Args:
        text: Text with **bold** markdown syntax
    
    Returns:
        Text with <b> tags for ReportLab
    """
    if not text:
        return text
    
    # ReportLab's XML parser collapses whitespace before inline tags.
    # Capture an optional leading space and emit it as &#32; so it is preserved.
    return re.sub(r'( ?)\*\*(.+?)\*\*', lambda m: (('&#32;' if m.group(1) else '') + f'<b>{m.group(2)}</b>'), text)


def strip_bold_syntax(text: str) -> str:
    """
    Remove **bold** markers completely
    
    Args:
        text: Text with **bold** markdown
    
    Returns:
        Plain text without ** markers
    """
    if not text:
        return text
    
    return re.sub(r'\*\*(.+?)\*\*', r'\1', text)