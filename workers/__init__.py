#!/usr/bin/env python3
"""
Workers package - Template system and content generation
"""

# Template system
from .template_engine import TemplateEngine
from .template_loader import TemplateLoader, TemplateSet
from .content_generator import ContentGenerator, ContentGeneratorFactory

# Desktop App integration
from .desktop_app_adapter import DesktopAppContentAdapter

__all__ = [
    'TemplateEngine',
    'TemplateLoader',
    'TemplateSet',
    'ContentGenerator',
    'ContentGeneratorFactory',
    'DesktopAppContentAdapter',
]