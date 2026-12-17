#!/usr/bin/env python3
"""
Template Loader - Load, cache, and manage templates
Supports multiple template sets, hot-reload, validation
"""

import os
import yaml
from pathlib import Path
from typing import Dict, Optional, List
from dataclasses import dataclass
import logging
from shared.paths import get_resource_path, get_app_data_dir
from shared.atomic_io import write_text_atomic

logger = logging.getLogger(__name__)


@dataclass
class TemplateSet:
    """A named collection of template files with metadata."""
    name: str
    display_name: str
    description: str
    author: str
    version: str
    templates: Dict[str, str]  # template_name -> content
    
    @classmethod
    def from_directory(cls, path: Path, fallback_dir: Optional[Path] = None):
        """Load a template set by reading metadata.yaml and all .txt files from a directory.

        Args:
            path: Template set directory (a profile directory in normal use).
            fallback_dir: Directory read when a template file is absent from
                *path* — the bundled default set. Profiles created before a
                template existed (e.g. address.txt) would otherwise surface a
                ``[MISSING TEMPLATE: …]`` marker in the editor.
        """
        # Load metadata
        metadata_path = path / 'metadata.yaml'
        if metadata_path.exists():
            with open(metadata_path, 'r', encoding='utf-8') as f:
                metadata = yaml.safe_load(f)
        else:
            metadata = {
                'display_name': path.name,
                'description': 'No description',
                'author': 'Unknown',
                'version': '1.0'
            }
        
        # Load all template files
        templates = {}
        template_files = {
            'letter_1': 'letter_1.txt',
            'letter_2': 'letter_2.txt',
            'email_1': 'email_1.txt',
            'email_2': 'email_2.txt',
            'contact_max': 'contact_max.txt',
            'address': 'address.txt',
        }
        
        for template_name, filename in template_files.items():
            template_path = path / filename
            if not template_path.exists() and fallback_dir is not None:
                bundled_path = fallback_dir / filename
                if bundled_path.exists():
                    logger.info(
                        f"Template '{filename}' missing in {path.name}; "
                        "using the bundled default"
                    )
                    template_path = bundled_path
            if template_path.exists():
                with open(template_path, 'r', encoding='utf-8') as f:
                    templates[template_name] = f.read()
            else:
                logger.warning(f"Template file missing: {template_path}")
                templates[template_name] = f"[MISSING TEMPLATE: {filename}]"
        
        return cls(
            name=path.name,
            display_name=metadata.get('display_name', path.name),
            description=metadata.get('description', ''),
            author=metadata.get('author', 'Unknown'),
            version=metadata.get('version', '1.0'),
            templates=templates
        )


class TemplateLoader:
    """Loads, caches, and manages multiple template sets from disk."""
    
    def __init__(self, templates_dir: Optional[str] = None):
        """
        Initialize template loader.

        Args:
            templates_dir: Base directory containing template sets.
                           Defaults to <app_data_dir>/profiles/ so that each
                           company profile directory is treated as a template set.
        """
        # Bundled read-only templates – used only for seeding new profiles
        self.bundled_dir = Path(str(get_resource_path('templates')))

        if templates_dir is None:
            templates_dir = str(get_app_data_dir() / 'profiles')
        elif not os.path.isabs(templates_dir):
            templates_dir = str(get_resource_path(templates_dir))
        self.templates_dir = Path(templates_dir)
        self.template_sets: Dict[str, TemplateSet] = {}
        self.active_set: Optional[str] = None
        self._file_timestamps: Dict[str, float] = {}
        
        # Load all template sets
        self.discover_template_sets()
        
        # ProfileManager and every other owner choose the set they need
        if 'default' in self.template_sets:
            self.active_set = 'default'
        elif self.template_sets:
            self.active_set = list(self.template_sets.keys())[0]
    
    def _bundled_default_dir(self) -> Optional[Path]:
        """Return the bundled 'default' template dir, or None if unavailable."""
        bundled_default = self.bundled_dir / 'default'
        return bundled_default if bundled_default.exists() else None

    def discover_template_sets(self):
        """Scan the templates directory and load each subdirectory as a TemplateSet."""
        if not self.templates_dir.exists():
            logger.warning(f"Templates directory not found: {self.templates_dir}")
            self.templates_dir.mkdir(parents=True, exist_ok=True)
            return
        
        for item in self.templates_dir.iterdir():
            if item.is_dir() and not item.name.startswith('.'):
                try:
                    template_set = TemplateSet.from_directory(
                        item, fallback_dir=self._bundled_default_dir()
                    )
                    self.template_sets[template_set.name] = template_set
                    logger.info(f"✅ Loaded template set: {template_set.name}")
                except Exception as e:
                    logger.error(f"❌ Failed to load template set {item.name}: {e}")
    
    def get_template(self, template_name: str, template_set: Optional[str] = None) -> str:
        """Return the content of a named template from the given (or active) set."""
        set_name = template_set or self.active_set
        
        if not set_name or set_name not in self.template_sets:
            raise ValueError(f"Template set not found: {set_name}")
        
        template_set_obj = self.template_sets[set_name]
        
        if template_name not in template_set_obj.templates:
            raise ValueError(f"Template not found: {template_name} in set {set_name}")
        
        return template_set_obj.templates[template_name]
    
    def get_all_templates(self, template_set: Optional[str] = None) -> Dict[str, str]:
        """Return a copy of all template contents from the given (or active) set."""
        set_name = template_set or self.active_set
        
        if not set_name or set_name not in self.template_sets:
            raise ValueError(f"Template set not found: {set_name}")
        
        return self.template_sets[set_name].templates.copy()
    
    def list_template_sets(self) -> List[str]:
        """Return the names of all discovered template sets."""
        return list(self.template_sets.keys())
    
    def get_template_set_info(self, template_set: Optional[str] = None) -> Dict:
        """Return metadata (name, author, version, template list) for the given set."""
        set_name = template_set or self.active_set
        
        if not set_name or set_name not in self.template_sets:
            raise ValueError(f"Template set not found: {set_name}")
        
        ts = self.template_sets[set_name]
        return {
            'name': ts.name,
            'display_name': ts.display_name,
            'description': ts.description,
            'author': ts.author,
            'version': ts.version,
            'templates': list(ts.templates.keys())
        }
    
    def set_active_set(self, template_set: str):
        """Switch the active template set by name."""
        if template_set not in self.template_sets:
            raise ValueError(f"Template set not found: {template_set}")
        
        self.active_set = template_set
        logger.info(f"✅ Active template set: {template_set}")
    
    def reload(self, template_set: Optional[str] = None):
        """Re-read one or all template sets from disk, refreshing the in-memory cache."""
        if template_set:
            # Reload specific set
            set_path = self.templates_dir / template_set
            if set_path.exists():
                self.template_sets[template_set] = TemplateSet.from_directory(
                    set_path, fallback_dir=self._bundled_default_dir()
                )
                logger.info(f"✅ Reloaded template set: {template_set}")
        else:
            # Reload all sets
            self.template_sets.clear()
            self.discover_template_sets()
            logger.info("✅ Reloaded all template sets")
    
    def validate_template_set(self, template_set: Optional[str] = None) -> Dict[str, bool]:
        """Check that all required templates exist and are non-empty. Returns name -> valid."""
        set_name = template_set or self.active_set
        
        if not set_name or set_name not in self.template_sets:
            return {}
        
        ts = self.template_sets[set_name]
        
        required_templates = [
            'letter_1', 'letter_2',
            'email_1', 'email_2',
            'contact_max'
        ]
        
        validation = {}
        for template_name in required_templates:
            content = ts.templates.get(template_name, '')
            # Basic validation: not empty and not missing placeholder
            valid = bool(content and '[MISSING TEMPLATE' not in content)
            validation[template_name] = valid
        
        return validation
    
    def save_template(self, template_name: str, content: str, template_set: Optional[str] = None):
        """Write a template's content to disk and update the in-memory cache."""
        set_name = template_set or self.active_set
        
        if not set_name:
            raise ValueError("No active template set")
        
        # Update in memory
        if set_name in self.template_sets:
            self.template_sets[set_name].templates[template_name] = content
        
        # Save to disk
        template_files = {
            'letter_1': 'letter_1.txt',
            'letter_2': 'letter_2.txt',
            'email_1': 'email_1.txt',
            'email_2': 'email_2.txt',
            'contact_max': 'contact_max.txt',
            'address': 'address.txt',
        }

        if template_name in template_files:
            filename = template_files[template_name]
            file_path = self.templates_dir / set_name / filename
            # Atomic write so an interrupted save can't truncate the template.
            write_text_atomic(file_path, content)

            logger.info(f"✅ Saved template: {template_name} to {set_name}")
        else:
            raise ValueError(f"Unknown template name: {template_name}")
    
    def create_template_set(self, name: str, display_name: str, description: str = '',
                           copy_from: Optional[str] = None):
        """Create a new template set directory, optionally copying from an existing set."""
        set_path = self.templates_dir / name
        
        if set_path.exists():
            raise ValueError(f"Template set already exists: {name}")
        
        set_path.mkdir(parents=True, exist_ok=True)
        
        # Create metadata
        metadata = {
            'display_name': display_name,
            'description': description,
            'author': 'User',
            'version': '1.0'
        }
        
        with open(set_path / 'metadata.yaml', 'w', encoding='utf-8') as f:
            yaml.dump(metadata, f)
        
        # Copy templates if requested
        if copy_from and copy_from in self.template_sets:
            source_set = self.template_sets[copy_from]
            for template_name, content in source_set.templates.items():
                self.save_template(template_name, content, name)
        elif self.bundled_dir.exists():
            # Seed from bundled default templates
            import shutil
            bundled_default = self.bundled_dir / 'default'
            src = bundled_default if bundled_default.exists() else None
            if src:
                for f in src.iterdir():
                    if f.suffix == '.txt':
                        shutil.copy2(str(f), str(set_path / f.name))
            else:
                for template_name in ['letter_1', 'letter_2', 'email_1', 'email_2',
                                      'contact_max', 'address']:
                    self.save_template(template_name, '[New template - add content here]', name)
        else:
            # Create empty templates
            for template_name in ['letter_1', 'letter_2', 'email_1', 'email_2',
                                      'contact_max', 'address']:
                self.save_template(template_name, '[New template - add content here]', name)
        
        # Reload to pick up new set
        self.reload(name)
        
        logger.info(f"✅ Created template set: {name}")


# =============================================================================
# USAGE EXAMPLE
# =============================================================================

def example_usage():
    """Example usage"""
    # Initialize loader
    loader = TemplateLoader('templates')
    
    # List available sets
    print("Available template sets:", loader.list_template_sets())
    
    # Get active set info
    if loader.active_set:
        info = loader.get_template_set_info()
        print(f"\nActive set: {info['display_name']}")
        print(f"Description: {info['description']}")
        print(f"Templates: {info['templates']}")
    
    # Get a template
    if loader.active_set:
        try:
            letter1 = loader.get_template('letter_1')
            print(f"\nLetter 1 template length: {len(letter1)} chars")
        except ValueError as e:
            print(f"Error: {e}")
    
    # Validate
    validation = loader.validate_template_set()
    print(f"\nValidation: {validation}")


if __name__ == "__main__":
    example_usage()