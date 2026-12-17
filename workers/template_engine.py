#!/usr/bin/env python3
"""
Template Engine - Professional template processing
Supports variables, conditionals, loops, filters
"""

import logging
import re
from typing import Dict, Any, Callable, Optional
from datetime import datetime, date

logger = logging.getLogger(__name__)

#: Templates whose text becomes PDF markup (``workers.pdf_generator``).
LETTER_TEMPLATES = frozenset({'letter_1', 'letter_2'})

#: The characters that are markup in a letter: ReportLab's and the template tags'.
_PDF_MARKUP = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '{': '&#123;', '}': '&#125;'}


def escape_pdf_markup(text: str) -> str:
    """Return *text* so that a PDF letter prints it literally.

    ReportLab reads a paragraph as markup: an ``<a href>`` in a company name
    would become a link and an ``<img src>`` would be fetched. A space before
    such a character is written as ``&#32;``: ReportLab drops a plain one after
    a word with soft hyphens ("Müller& Söhne"), as before a bold text
    (:mod:`workers.bold_converter`).

    Args:
        text: A value from the database or the AI, or a finished address line.

    Returns:
        The text with ``&``, ``<``, ``>`` and braces as character references.
    """
    return re.sub(r'( ?)([&<>{}])', lambda found: (
        ('&#32;' if found.group(1) else '') + _PDF_MARKUP[found.group(2)]), text)


class TemplateEngine:
    """Template engine supporting variables, conditionals, loops, filters, and comments."""
    
    def __init__(self):
        self.filters = self._default_filters()
        self.custom_filters = {}
    
    def render_template(self, name: str, template: str, context: Dict[str, Any]) -> str:
        """Render the text of the template *name*, as its output needs the values.

        A letter becomes PDF markup, so its values are escaped
        (:func:`escape_pdf_markup`) while the template's own formatting stays.
        Mails and contact forms get the values as they are.

        Args:
            name: The template's name, e.g. ``letter_1`` or ``email_1``.
            template: Its text.
            context: The values of the placeholders.

        Returns:
            The rendered text.
        """
        return self.render(template, context,
                           escape_pdf_markup if name in LETTER_TEMPLATES else None)

    def render(self, template: str, context: Dict[str, Any],
               escape: Optional[Callable[[str], str]] = None) -> str:
        """Render a template string by processing comments, conditionals, loops, and variables.

        Args:
            template: The template text.
            context: The values of the placeholders.
            escape: Applied to each inserted value, after its filter; the
                template's own text is never escaped.

        Returns:
            The rendered text.
        """
        # Remove comments
        template = self._remove_comments(template)
        
        # Process conditionals
        template = self._process_conditionals(template, context)
        
        # Process loops
        template = self._process_loops(template, context, escape)
        
        # Process variables with filters
        template = self._process_variables(template, context, escape)
        
        return template
    
    def _remove_comments(self, template: str) -> str:
        """Strip {# ... #} comment blocks from the template."""
        return re.sub(r'\{#.*?#\}', '', template, flags=re.DOTALL)
    
    def _process_conditionals(self, template: str, context: Dict) -> str:
        """Evaluate {if condition}...{endif} blocks (supports ==, !=, not)."""
        pattern = r'\{if\s+(.+?)\}(.*?)\{endif\}'
        
        def replace_conditional(match):
            condition = match.group(1).strip()
            content = match.group(2)
            
            # Evaluate condition
            if self._eval_condition(condition, context):
                return content
            return ''
        
        return re.sub(pattern, replace_conditional, template, flags=re.DOTALL)
    
    def _eval_condition(self, condition: str, context: Dict) -> bool:
        """Safely evaluate a condition string against the context dict."""
        # Handle "not variable"
        if condition.startswith('not '):
            var = condition[4:].strip()
            return not self._get_value(var, context)
        
        # Handle "variable == value"
        if '==' in condition:
            parts = condition.split('==')
            left = self._get_value(parts[0].strip(), context)
            right = parts[1].strip().strip('"\'')
            return str(left) == right
        
        # Handle "variable != value"
        if '!=' in condition:
            parts = condition.split('!=')
            left = self._get_value(parts[0].strip(), context)
            right = parts[1].strip().strip('"\'')
            return str(left) != right
        
        # Simple existence check
        return bool(self._get_value(condition, context))
    
    def _process_loops(self, template: str, context: Dict,
                       escape: Optional[Callable[[str], str]] = None) -> str:
        """Expand {for item in list}...{endfor} blocks by iterating over context lists."""
        pattern = r'\{for\s+(\w+)\s+in\s+(\w+)\}(.*?)\{endfor\}'
        
        def replace_loop(match):
            item_name = match.group(1)
            list_name = match.group(2)
            content = match.group(3)
            
            items = self._get_value(list_name, context)
            if not items or not isinstance(items, (list, tuple)):
                return ''
            
            result = []
            for item in items:
                # Create new context with loop variable
                loop_context = {**context, item_name: item}
                # Render content with loop context
                rendered = self._process_variables(content, loop_context, escape)
                result.append(rendered)
            
            return ''.join(result)
        
        return re.sub(pattern, replace_loop, template, flags=re.DOTALL)
    
    def _process_variables(self, template: str, context: Dict,
                           escape: Optional[Callable[[str], str]] = None) -> str:
        """Substitute {variable} and {variable|filter} expressions, skipping formatting tags."""
        pattern = r'\{([^{}]+)\}'
        
        def replace_var(match):
            expr = match.group(1).strip()
            
            # Skip formatting tags: {right}, {center}, {left}, {/...}, {blank:x}, {br}, {blue}
            if expr in ['right', 'center', 'left', 'br', 'blue'] or expr.startswith('/') or expr.startswith('blank:'):
                return match.group(0)  # Return unchanged

            # {ki_url_text:LANG} — the :LANG suffix is a generation-time language
            # hint for the Gemini prompt; at render time it resolves to the stored
            # ki_url_text value (the paragraph is already in the chosen language).
            if expr.startswith('ki_url_text:'):
                expr = 'ki_url_text'

            # Check if has filter
            if '|' in expr:
                parts = expr.split('|', 1)
                var_name = parts[0].strip()
                filter_expr = parts[1].strip()
                
                value = self._get_value(var_name, context)
                result = self._apply_filter(value, filter_expr, context)
            else:
                # Simple variable
                value = self._get_value(expr, context)
                result = self._to_string(value)
            
            # No backslash escaping here: this function is re.sub's repl
            # CALLABLE, and Python processes backslash escapes only when repl
            # is a string. Escaping doubled every backslash that reached a
            # template - a company name, an address line, an AI paragraph.
            return escape(result) if escape else result
        
        return re.sub(pattern, replace_var, template)
    
    def _get_value(self, path: str, context: Dict) -> Any:
        """Resolve a dotted path (e.g. 'user.name') against the context dict."""
        if '.' in path:
            parts = path.split('.')
            value = context
            for part in parts:
                if isinstance(value, dict):
                    value = value.get(part)
                else:
                    return None
            return value
        
        return context.get(path)
    
    def _apply_filter(self, value: Any, filter_expr: str, context: Dict) -> str:
        """Parse and apply a filter expression (e.g. 'upper', 'default:"N/A"') to a value."""
        # Parse filter with arguments
        if ':' in filter_expr:
            filter_name, args = filter_expr.split(':', 1)
            args = args.strip().strip('"\'')
        else:
            filter_name = filter_expr
            args = None
        
        # Get filter function
        filter_func = self.custom_filters.get(filter_name) or self.filters.get(filter_name)
        
        if not filter_func:
            return self._to_string(value)
        
        # Apply filter
        try:
            if args:
                return filter_func(value, args)
            return filter_func(value)
        except Exception as e:
            logger.debug("Filter %s failed on value %r: %s", filter_name, value, e)
            return self._to_string(value)
    
    def _to_string(self, value: Any) -> str:
        """Convert a value to string, formatting dates as DD.MM.YYYY."""
        if value is None:
            return ''
        if isinstance(value, (date, datetime)):
            return value.strftime('%d.%m.%Y')
        return str(value)
    
    def _default_filters(self) -> Dict[str, Callable]:
        """Return the built-in filter registry (upper, lower, default, date, truncate, etc.)."""
        return {
            'upper': lambda v: str(v).upper(),
            'lower': lambda v: str(v).lower(),
            'title': lambda v: str(v).title(),
            'capitalize': lambda v: str(v).capitalize(),
            
            'default': lambda v, default: default if not v else str(v),
            
            'date': lambda v, fmt: v.strftime(fmt) if isinstance(v, (date, datetime)) else str(v),
            
            'strip': lambda v: str(v).strip(),
            'replace': lambda v, args: str(v).replace(*args.split(',')),
            
            'length': lambda v: str(len(v)) if v else '0',
            
            'truncate': lambda v, length: str(v)[:int(length)] + '...' if len(str(v)) > int(length) else str(v),
        }
    
    def add_filter(self, name: str, func: Callable):
        """Register a single custom filter by name."""
        self.custom_filters[name] = func
    
    def add_filters(self, filters: Dict[str, Callable]):
        """Register multiple custom filters from a dict."""
        self.custom_filters.update(filters)


# =============================================================================
# USAGE EXAMPLES
# =============================================================================

def example_usage():
    """Example usage of template engine"""
    
    engine = TemplateEngine()
    
    # Example 1: Simple variables
    template1 = """
Hello {name}!
Your email is {email}.
"""
    context1 = {'name': 'Thomas', 'email': 'test@example.com'}
    result1 = engine.render(template1, context1)
    print("Example 1:", result1)
    
    # Example 2: Filters
    template2 = """
Name: {name|upper}
Default: {missing|default:"N/A"}
Date: {date|date:"%d.%m.%Y"}
"""
    context2 = {
        'name': 'thomas',
        'date': datetime(2026, 1, 13)
    }
    result2 = engine.render(template2, context2)
    print("Example 2:", result2)
    
    # Example 3: Conditionals
    template3 = """
{if titel}
Sehr geehrter {titel} {nachname},
{endif}
{if not titel}
Sehr geehrter Herr {nachname},
{endif}
"""
    context3 = {'titel': 'Dr.', 'nachname': 'Müller'}
    result3 = engine.render(template3, context3)
    print("Example 3:", result3)
    
    # Example 4: Loops
    template4 = """
Benefits:
{for benefit in benefits}
- {benefit}
{endfor}
"""
    context4 = {
        'benefits': ['80% Förderung', '20% Prämie', 'Kostenlos']
    }
    result4 = engine.render(template4, context4)
    print("Example 4:", result4)
    
    # Example 5: Comments
    template5 = """
Hello {name}!
{# This is a comment and won't appear #}
Goodbye!
"""
    context5 = {'name': 'Thomas'}
    result5 = engine.render(template5, context5)
    print("Example 5:", result5)


if __name__ == "__main__":
    example_usage()