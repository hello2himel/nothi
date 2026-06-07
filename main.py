#!/usr/bin/env python3

"""
NOTHI
PDF Imposition / Collage Tool

Requirements:
    pip install pymupdf reportlab

Features:
    - Any grid size (rows x cols)
    - Portrait or landscape output
    - Optional cover page
    - A4 output
    - Print-friendly cover
    - CLI wizard
"""

import math
import tempfile
from pathlib import Path

import fitz  # PyMuPDF
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4, landscape


# ==========================================================
# COVER PAGE
# ==========================================================

def create_cover_page(title, subtitle="", note="", orientation="portrait"):
    pagesize = A4 if orientation == "portrait" else landscape(A4)

    temp_file = tempfile.NamedTemporaryFile(
        delete=False,
        suffix=".pdf"
    )

    c = canvas.Canvas(temp_file.name, pagesize=pagesize)

    width, height = pagesize

    c.setTitle(title)

    c.setFont("Helvetica-Bold", 28)
    c.drawCentredString(width / 2, height * 0.65, title)

    if subtitle.strip():
        c.setFont("Helvetica", 16)
        c.drawCentredString(width / 2, height * 0.58, subtitle)

    if note.strip():
        c.setFont("Helvetica", 11)
        c.drawCentredString(width / 2, height * 0.50, note)

    c.save()

    return temp_file.name


# ==========================================================
# USER INPUT
# ==========================================================

def ask_orientation():
    while True:
        print("\nOrientation")
        print("1. Portrait")
        print("2. Landscape")

        choice = input("Select: ").strip()

        if choice == "1":
            return "portrait"

        if choice == "2":
            return "landscape"

        print("Invalid choice.")


def ask_positive_int(prompt):
    while True:
        try:
            value = int(input(prompt).strip())

            if value > 0:
                return value

        except ValueError:
            pass

        print("Enter a positive integer.")


# ==========================================================
# MAIN IMPOSING LOGIC
# ==========================================================

def impose_pdf(
    input_pdf,
    output_pdf,
    rows,
    cols,
    orientation="portrait",
    cover_pdf=None
):
    source = fitz.open(input_pdf)

    output = fitz.open()

    # Page size
    if orientation == "portrait":
        page_width = A4[0]
        page_height = A4[1]
    else:
        page_width, page_height = landscape(A4)

    # ------------------------------------------------------
    # Add cover page first if available
    # ------------------------------------------------------

    if cover_pdf:
        cover_doc = fitz.open(cover_pdf)

        output.insert_pdf(cover_doc)

        cover_doc.close()

    # ------------------------------------------------------
    # Grid calculations
    # ------------------------------------------------------

    capacity = rows * cols

    cell_width = page_width / cols
    cell_height = page_height / rows

    total_pages = len(source)

    current_output_page = None

    for index in range(total_pages):

        if index % capacity == 0:
            current_output_page = output.new_page(
                width=page_width,
                height=page_height
            )

        src_page = source[index]

        slot = index % capacity

        row = slot // cols
        col = slot % cols

        x0 = col * cell_width
        y0 = row * cell_height
        x1 = x0 + cell_width
        y1 = y0 + cell_height

        target_rect = fitz.Rect(
            x0,
            y0,
            x1,
            y1
        )

        current_output_page.show_pdf_page(
            target_rect,
            source,
            index,
            keep_proportion=True
        )

    output.save(
        output_pdf,
        garbage=4,
        deflate=True
    )

    output.close()
    source.close()


# ==========================================================
# BANNER
# ==========================================================

def banner():
    print()
    print("====================================")
    print("            NOTHI")
    print("      PDF Imposition Tool")
    print("====================================")
    print()


# ==========================================================
# MAIN
# ==========================================================

def main():
    banner()

    pdf_path = input("Source PDF: ").strip()

    if not Path(pdf_path).exists():
        print("\nFile not found.")
        return

    print("\nGrid Layout")

    rows = ask_positive_int("Rows: ")
    cols = ask_positive_int("Columns: ")

    orientation = ask_orientation()

    cover_choice = input(
        "\nAdd cover page? (y/n): "
    ).strip().lower()

    cover_pdf = None

    if cover_choice == "y":
        print()

        title = input("Title: ").strip()
        subtitle = input("Subtitle (optional): ").strip()
        note = input("Extra text (optional): ").strip()

        cover_pdf = create_cover_page(
            title=title,
            subtitle=subtitle,
            note=note,
            orientation=orientation
        )

    default_output = (
        Path(pdf_path).stem
        + "_nothi.pdf"
    )

    output_file = input(
        f"\nOutput file [{default_output}]: "
    ).strip()

    if not output_file:
        output_file = default_output

    print("\nGenerating...")

    impose_pdf(
        input_pdf=pdf_path,
        output_pdf=output_file,
        rows=rows,
        cols=cols,
        orientation=orientation,
        cover_pdf=cover_pdf
    )

    print(f"\nDone.")
    print(f"Saved: {output_file}")


if __name__ == "__main__":
    main()