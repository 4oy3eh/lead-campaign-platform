#!/usr/bin/env python3
"""
STANDALONE TEST - All code embedded, no imports
Tests {right}, {center}, {blank:x} tags
"""

import os
import re
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT

# Test letter with tags
TEST_LETTER = """Test Firma GmbH
Herr Test Schmidt
Teststrasse 123
12345 Teststadt

{blank:6}

{right}21.12.2024{/right}

Sehr geehrter Herr Schmidt,

im Rahmen einer Recherche sind wir auf Ihr Unternehmen aufmerksam geworden.

{center}**Wichtiger zentraler Text**{/center}

Viele Unternehmen ächzen unter Bürokratie.

{blank:4}

Mit freundlichen Grüßen,

{blank:0.5}

Erika Musterfrau
Muster Beratung"""

def convert_bold(text):
    """Convert **text** to <strong>text</strong>"""
    return re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)

def generate_pdf(letter_text, output_path):
    """Generate PDF with tag support"""
    
    print("\n" + "="*80)
    print("📝 GENERATING PDF")
    print("="*80)
    print(f"Input text:\n{letter_text}\n")
    print("="*80)
    
    # Create PDF
    doc = SimpleDocTemplate(
        output_path,
        pagesize=A4,
        rightMargin=2.5*cm,
        leftMargin=2.5*cm,
        topMargin=3*cm,
        bottomMargin=4*cm
    )
    
    # Styles
    letter_style = ParagraphStyle(
        'Letter',
        fontName='Times-Roman',
        fontSize=12,
        leading=16,
        alignment=TA_LEFT
    )
    
    story = []
    
    # ========================================================================
    # EXTRACT ADDRESS
    # ========================================================================
    
    lines = letter_text.split('\n')
    
    print("🔍 Extracting address...")
    recipient_lines = []
    skipped_tags = []  # ✅ Save skipped tags
    address_count = 0
    skip_count = 0
    
    for i, line in enumerate(lines):
        line_stripped = line.strip()
        
        # SKIP tags but SAVE them
        if line_stripped.startswith('{') and '}' in line_stripped:
            print(f"  Line {i}: SKIP tag: {line_stripped}")
            skipped_tags.append(line)  # ✅ Save for later
            skip_count += 1
            continue
        
        if line_stripped and address_count < 5:
            print(f"  Line {i}: ADDRESS: {line_stripped}")
            recipient_lines.append(line_stripped)
            address_count += 1
            skip_count += 1
        elif address_count >= 5:
            skip_count = i
            break
        else:
            skip_count += 1
    
    print(f"✅ Address extracted: {address_count} lines, skip_count={skip_count}")
    print(f"✅ Skipped tags: {len(skipped_tags)} tags saved")
    
    # Render address
    story.append(Spacer(1, 2*cm))
    for line in recipient_lines:
        story.append(Paragraph(line, letter_style))
    story.append(Spacer(1, 2*cm))
    
    # ========================================================================
    # PROCESS CONTENT
    # ========================================================================
    
    # ✅ ADD BACK skipped tags + remaining content
    remaining_text = '\n'.join(skipped_tags) + '\n' + '\n'.join(lines[skip_count:])
    
    print("\n" + "="*80)
    print("🔍 PROCESSING TAGS")
    print("="*80)
    print(f"Remaining text:\n{remaining_text}\n")
    
    # Process {blank:x}
    blank_data = {}
    blank_counter = [0]
    
    def replace_blank(match):
        size = float(match.group(1))
        idx = blank_counter[0]
        blank_data[idx] = size
        marker = f'__BLANK_{idx}__'
        print(f"  📍 BLANK: {match.group(0)} → {marker} (size={size}cm)")
        blank_counter[0] += 1
        return marker
    
    remaining_text = re.sub(r'\{blank:([\d.]+)\}', replace_blank, remaining_text)
    print(f"✅ Found {len(blank_data)} blanks")
    
    # Process {right}, {center}, {left}
    align_data = {}
    align_counter = [0]
    
    def replace_align(match):
        align_type = match.group(1)
        content = match.group(2).strip()
        idx = align_counter[0]
        align_data[idx] = (align_type, content)
        marker = f'__ALIGN_{idx}__'
        print(f"  📍 ALIGN: {{{align_type}}} → {marker}, content='{content}'")
        align_counter[0] += 1
        return marker
    
    remaining_text = re.sub(
        r'\{(right|center|left)\}(.*?)\{/\1\}',
        replace_align,
        remaining_text,
        flags=re.DOTALL
    )
    print(f"✅ Found {len(align_data)} alignments")
    
    print(f"\nProcessed text:\n{remaining_text}\n")
    print("="*80)
    
    # ========================================================================
    # SPLIT AND RENDER
    # ========================================================================
    
    # Split by single newline and group into paragraphs
    lines_list = remaining_text.split('\n')
    paragraphs = []
    current_para = []
    
    for line in lines_list:
        line_stripped = line.strip()
        if line_stripped:
            current_para.append(line_stripped)
        else:
            if current_para:
                paragraphs.append('\n'.join(current_para))
                current_para = []
    
    if current_para:
        paragraphs.append('\n'.join(current_para))
    
    print(f"\n🔍 Processing {len(paragraphs)} paragraphs:")
    
    for i, para in enumerate(paragraphs):
        print(f"\n  [{i}] '{para[:60]}...'")
        
        # ✅ Split paragraph into lines to find multiple markers
        para_lines = para.split('\n')
        
        for line in para_lines:
            line_stripped = line.strip()
            if not line_stripped:
                continue
            
            # Check BLANK marker
            if line_stripped.startswith('__BLANK_') and line_stripped.endswith('__'):
                match = re.search(r'__BLANK_(\d+)__', line_stripped)
                if match:
                    idx = int(match.group(1))
                    if idx in blank_data:
                        size = blank_data[idx]
                        print(f"       ✅ BLANK: Adding {size}cm space")
                        story.append(Spacer(1, size*cm))
                        continue
            
            # Check ALIGN marker
            if line_stripped.startswith('__ALIGN_') and line_stripped.endswith('__'):
                match = re.search(r'__ALIGN_(\d+)__', line_stripped)
                if match:
                    idx = int(match.group(1))
                    if idx in align_data:
                        align_type, content = align_data[idx]
                        print(f"       ✅ ALIGN: type={align_type}, content='{content}'")
                        
                        content_bold = convert_bold(content)
                        
                        if align_type == 'right':
                            style = ParagraphStyle('Right', parent=letter_style, alignment=TA_RIGHT)
                            table = Table([[Paragraph(content_bold, style)]], colWidths=[doc.width])
                            table.setStyle(TableStyle([('ALIGN', (0,0), (-1,-1), 'RIGHT')]))
                            story.append(table)
                        elif align_type == 'center':
                            style = ParagraphStyle('Center', parent=letter_style, alignment=TA_CENTER)
                            table = Table([[Paragraph(content_bold, style)]], colWidths=[doc.width])
                            table.setStyle(TableStyle([('ALIGN', (0,0), (-1,-1), 'CENTER')]))
                            story.append(table)
                        else:
                            story.append(Paragraph(content_bold, letter_style))
                        
                        story.append(Spacer(1, 0.3*cm))
                        continue
            
            # Regular text line (not a marker)
            if not line_stripped.startswith('__'):
                print(f"       → Text: '{line_stripped[:40]}...'")
                para_bold = convert_bold(line_stripped)
                story.append(Paragraph(para_bold, letter_style))
                story.append(Spacer(1, 0.3*cm))
    
    print("\n" + "="*80)
    print("✅ Building PDF...")
    print("="*80)
    
    # Build PDF
    doc.build(story)
    
    return output_path


if __name__ == "__main__":
    # Use current directory
    output_path = os.path.join(os.getcwd(), "test_standalone.pdf")
    
    print("\n" + "🔵"*40)
    print("STANDALONE TEST - Tags in PDF")
    print("🔵"*40)
    
    generate_pdf(TEST_LETTER, output_path)
    
    if os.path.exists(output_path):
        print("\n✅ SUCCESS!")
        print(f"📄 PDF created: {output_path}")
        print(f"   Size: {os.path.getsize(output_path)} bytes")
        print("\nOpen the PDF and check:")
        print("  ✅ '21.12.2024' should be RIGHT-aligned")
        print("  ✅ 'Wichtiger zentraler Text' should be CENTERED")
        print("  ✅ 6cm space after address")
        print("  ✅ 4cm space before signature")
        print("  ✅ 0.5cm space in signature")
    else:
        print("\n❌ FAILED - PDF not created")