# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Independent Office/ZIP metrics using generic parsers, loaded only when needed."""

from __future__ import annotations

import itertools
import operator
import re
import zipfile
from difflib import SequenceMatcher
from io import BytesIO
from xml.etree import ElementTree as ET

from rule_support import BlockedRule, optional

DOC_METRICS = {
    "compare_docx_files",
    "compare_docx_tables",
    "compare_line_spacing",
    "compare_font_names",
    "compare_subscript_contains",
    "has_page_numbers_in_footers",
    "is_first_line_centered",
    "check_tabstops",
    "evaluate_strike_through_last_paragraph",
    "check_italic_font_size_14",
    "find_default_font",
    "compare_highlighted_text",
    "check_highlighted_words",
}
METRICS = DOC_METRICS | {"compare_table", "compare_zip_files", "compare_pdfs"}
TABLE_TYPES = {"sheet_name", "sheet_data", "sheet_print", "freeze", "zoom", "chart", "pivot_table", "check_cell", "style"}


def paragraphs(path):
    if path.endswith(".docx"):
        return [p.text for p in optional("docx").Document(path).paragraphs]
    if path.endswith(".odt"):
        document = optional("odf.opendocument").load(path)
        nodes = document.getElementsByType(optional("odf.text").P)
        texts = []
        for node in nodes:
            parts = []
            for child in node.childNodes:
                if child.nodeType == child.TEXT_NODE:
                    parts.append(child.data)
                elif child.nodeType == child.ELEMENT_NODE and child.tagName == "text:span":
                    parts.extend(x.data for x in child.childNodes if x.nodeType == x.TEXT_NODE)
            texts.append("".join(parts))
        return texts
    raise BlockedRule("document_format_not_supported")


def compare_documents(a, b, options):
    if not a or not b or not ((a.endswith(".docx") and b.endswith(".docx")) or (a.endswith(".odt") and b.endswith(".odt"))):
        return 0
    left, right = paragraphs(a), paragraphs(b)
    if options.get("ignore_order", False):
        left, right = sorted(left), sorted(right)
    if options.get("ignore_blanks", True) or options.get("content_only", False):
        left = re.sub(r"\s+", " ", "\n".join(left)).strip()
        right = re.sub(r"\s+", " ", "\n".join(right)).strip()
    if options.get("ignore_case", False):
        left = left.lower() if isinstance(left, str) else [p.lower() for p in left]
        right = right.lower() if isinstance(right, str) else [p.lower() for p in right]
    if options.get("content_only", False):
        return optional("rapidfuzz.fuzz").ratio(left, right) / 100
    return int(left == right)


def document_metric(name, a, b, options):
    if name == "compare_docx_files":
        return compare_documents(a, b, options)
    if not a:
        return 0
    if name == "compare_highlighted_text":
        if not b:
            return 0

        def highlighted(path):
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            with zipfile.ZipFile(path) as archive:
                root = ET.fromstring(archive.read("word/document.xml"))
            result = set()
            for run in root.findall(".//w:r", ns):
                value = run.find(".//w:highlight", ns)
                text = run.find(".//w:t", ns)
                if value is not None and value.get("{" + ns["w"] + "}val") != "none" and text is not None:
                    result.add(text.text)
            return result

        return int(highlighted(a) == highlighted(b))
    if name == "check_highlighted_words":
        if not b or not compare_documents(a, b, {}):
            return 0
        document = optional("odf.opendocument").load(a)
        for span in document.getElementsByType(optional("odf.text").Span):
            style_name = span.getAttribute("stylename")
            if style_name:
                for style in document.automaticstyles.childNodes:
                    if style.getAttribute("name") == style_name:
                        if any(prop.getAttribute("backgroundcolor") == "#ffff00" for prop in style.childNodes):
                            return 0
        return 1
    if name == "find_default_font":
        namespace = {"oor": "http://openoffice.org/2001/registry"}
        font = None
        for item in ET.parse(a).getroot().findall('.//item[@oor:path="/org.openoffice.Office.Writer/DefaultFont"]', namespace):
            for prop in item.findall('.//prop[@oor:name="Standard"]', namespace):
                for value in prop.findall("value"):
                    font = value.text
        return int(font == b["font_name"])
    document = optional("docx").Document(a)
    runs = [r for p in document.paragraphs for r in p.runs]
    if name == "compare_font_names":
        return int(all(r.font.name == b["font_name"] for r in runs))
    if name == "has_page_numbers_in_footers":
        return int(all(section.footer is not None and any(ch.isdigit() for ch in (section.footer.paragraphs[0].text if section.footer.paragraphs else "")) for section in document.sections))
    if name == "is_first_line_centered":
        return int(document.paragraphs[0].paragraph_format.alignment == 1)
    if not b:
        return 0
    gold = optional("docx").Document(b)
    if name == "compare_subscript_contains":
        return int(any(x.font.subscript and y.font.subscript for p, q in zip(document.paragraphs, gold.paragraphs, strict=False) for x, y in zip(p.runs, q.runs, strict=False)))
    if name == "compare_docx_tables":
        if len(document.tables) != len(gold.tables):
            return 0
        for table, other in zip(document.tables, gold.tables, strict=False):
            if len(table.rows) != len(other.rows) or len(table.columns) != len(other.columns):
                return 0
            for row in range(len(table.rows)):
                for col in range(len(table.columns)):
                    if table.cell(row, col).text.strip() != other.cell(row, col).text.strip():
                        return 0
        return 1
    if name == "check_tabstops":
        left = [p for p in document.paragraphs if p.text.strip()]
        right = [p for p in gold.paragraphs if p.text.strip()]
        if len(left) != len(right):
            return 0
        if options.get("word_number_split_by_tabstop") is not None:
            for p in left:
                words = [x for x in re.split(r"\s", p.text.split("\t")[options.get("index", 0)]) if x.strip()]
                if len(words) != options["word_number_split_by_tabstop"]:
                    return 0
        section = gold.sections[0]
        width = section.page_width - section.left_margin - section.right_margin
        difference = 0
        for p, q in zip(left, right, strict=False):

            def tabs(paragraph):
                return [t for t in paragraph.paragraph_format.tab_stops if t.alignment != 6 and not (t.alignment == 0 and t.position == 0)]

            x, y = tabs(p), tabs(q)
            if len(x) != len(y) or any(t.alignment != u.alignment for t, u in zip(x, y, strict=False)):
                return 0
            difference += sum(abs(t.position - u.position) for t, u in zip(x, y, strict=False)) / width
        return 1 - difference / len(left)  # Preserve partial/negative reference scores.
    if not compare_documents(a, b, {}):
        return 0
    if name == "compare_line_spacing":
        return int(
            len(document.paragraphs) == len(gold.paragraphs)
            and all(p.paragraph_format.line_spacing == q.paragraph_format.line_spacing for p, q in zip(document.paragraphs, gold.paragraphs, strict=False))
        )
    if name == "evaluate_strike_through_last_paragraph":
        return int(all(r.font.strike for r in document.paragraphs[-1].runs))
    if name == "check_italic_font_size_14":
        return int(all(not r.italic or (r.font.size is not None and r.font.size.pt == 14) for r in runs))
    raise BlockedRule("document_rule_not_implemented:" + name)


def chart_projection(sheet, props):
    supported = {"type", "legend", "title"}
    if not set(props) <= supported:
        raise BlockedRule("chart_properties_not_implemented")
    charts = {}
    for chart in sheet._charts:
        series = []
        for item in chart.series:

            def reference(value):
                for attr in ("numRef", "strRef"):
                    ref = getattr(value, attr, None)
                    if ref is not None and hasattr(ref, "f"):
                        return ref.f
                return ""

            series.append(reference(item.val) + "," + reference(item.cat))
        info = {}
        for prop in props:
            if prop == "type":
                info[prop] = chart.tagname
            elif prop == "legend":
                info[prop] = chart.legend.position if chart.legend is not None else None
            else:
                try:
                    info[prop] = chart.title.tx.rich.p[0].r[0].t
                except (AttributeError, IndexError, TypeError):
                    info[prop] = None
        charts[";".join(series)] = info
    return charts


def pivot_projection(sheet, props):
    if not set(props) <= {"col_fields", "row_fields", "filter", "selection", "ordered", "data_fields", "data_fields_name"}:
        raise BlockedRule("pivot_properties_not_implemented")
    pivots = {}
    for pivot in sheet._pivots:
        raw = [[(item.h, item.x) for item in field.items if item.x is not None] for field in pivot.pivotFields]
        trimmed = list(itertools.dropwhile(lambda row: not row, raw))
        bias = len(raw) - len(trimmed)
        selection = list(itertools.dropwhile(lambda row: not row, reversed(trimmed)))[::-1]
        right_bias = len(trimmed) - len(selection)
        source = pivot.cache.cacheSource
        first, last = source.worksheetSource.ref.split(":")
        convert = optional("openpyxl").utils.cell.coordinate_to_tuple
        first, last = convert(first), convert(last)
        key = f"{source.type};{(first[0], first[1] + bias)}:{(last[0], last[1] - right_bias)};{source.worksheetSource.sheet}"
        info = {}
        if "filter" in props or "selection" in props:
            info["selection"] = selection if "ordered" in props else [set(row) for row in selection]
        if "filter" in props:
            info["filter_fields"] = {field.fld for field in pivot.pageFields}
        for field in ("col", "row"):
            if field + "_fields" in props:
                info[field + "_fields"] = [item.x - bias for item in getattr(pivot, field + "Fields")]
        if "data_fields" in props:
            info["data_fields"] = [f"{item.fld - bias:d};{item.name if 'data_fields_name' in props else ''};{item.subtotal};{item.showDataAs}" for item in pivot.dataFields]
        pivots[key] = info
    return pivots


def cached_cell_value(path, sheet_name, coordinate):
    namespace = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        sheet_id = next(s.get("sheetId") for s in workbook.findall("s:sheets/s:sheet", namespace) if s.get("name") == sheet_name)
        cells = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet_id}.xml"))
        cell = cells.find(f'.//s:row/s:c[@r="{coordinate}"]', namespace)
        if cell is None:
            return None
        value = cell.find("s:v", namespace)
        if value is None:
            return None
        kind = cell.get("t", "n")
        if kind == "n":
            return float(value.text)
        if kind == "str":
            return value.text
        if kind == "s":
            strings = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            item = strings.findall("s:si", namespace)[int(value.text)]
            return "".join(t.text or "" for t in item.findall(".//s:t", namespace))
        return None  # Reference ignores inlineStr and boolean cached cells.


def cell_style(cell, prop, differential=None):
    target = differential or cell
    if prop.startswith("font_"):
        if cell.value is None:
            return None
        attr = {"color": "color", "bold": "bold", "italic": "italic", "underline": "underline", "size": "size", "name": "name", "family": "family"}[prop[5:]]
        value = getattr(target.font, attr)
        return value.rgb if attr == "color" else value
    if prop in {"bgcolor", "fgcolor"}:
        try:
            return getattr(target.fill, "bgColor" if prop == "bgcolor" else "fgColor").rgb
        except AttributeError:
            return None
    raise BlockedRule("cell_style_not_implemented:" + prop)


def styles(sheet, path, properties):
    result = {c.coordinate: [cell_style(c, prop) for prop in properties] for col in sheet.iter_cols() for c in col}
    for formatting in sheet.conditional_formatting:
        for rule in formatting.rules:
            if rule.type != "expression":
                raise BlockedRule("reference_conditional_format_type_not_implemented:" + rule.type, "protocol")
            condition = optional("formulas").Parser().ast("=" + rule.formula[0])[1].compile()
            arguments = []
            for c1, r1, c2, r2 in re.findall(r"\$([A-Z]{1,3})\$(\d+)(?::\$([A-Z]{1,3})\$(\d+))?", rule.formula[0]):
                # Keep reference's empty-range parsing/error behavior, not a guessed Excel engine.
                if c2 is None and r2 is None:
                    arguments.append(cached_cell_value(path, sheet.title, c1 + r1))
                else:
                    cell_range = optional("openpyxl").worksheet.cell_range.CellRange(f"{c1}{r1}:{c2}{r2}")
                    letter = optional("openpyxl").utils.get_column_letter
                    arguments.append([cached_cell_value(path, sheet.title, letter(col) + str(row)) for row, col in cell_range.cells])
            for area in formatting.cells:
                for row, col in area.cells:
                    cell = sheet.cell(row, col)
                    if condition(cached_cell_value(path, sheet.title, cell.coordinate), *arguments):
                        result[cell.coordinate] = [cell_style(cell, prop, rule.dxf) for prop in properties]
    return result


def table_metric(a, b, options):
    if a is None:
        return 0
    ox, pd = optional("openpyxl"), optional("pandas")
    try:
        left, left_data = ox.load_workbook(a), pd.ExcelFile(a)
    except (ValueError, zipfile.BadZipFile, ox.utils.exceptions.InvalidFileException):
        return 0
    right = ox.load_workbook(b) if b is not None else None
    right_data = pd.ExcelFile(b) if b is not None else None

    def select(index):
        book = left
        data = left_data
        path = a
        names = left.sheetnames
        if isinstance(index, int):
            return book, data, path, names[index] if index < len(names) else ""
        if index.startswith("E"):
            book, data, path, names = right, right_data, b, right.sheetnames
        if index[:2] in {"RI", "EI"}:
            n = int(index[2:])
            return book, data, path, names[n] if n < len(names) else ""
        if index[:2] in {"RN", "EN"}:
            return book, data, path, index[2:]
        raise ValueError("Invalid sheet selector")

    for rule in options["rules"]:
        kind = rule["type"]
        if kind == "sheet_name":
            passed = left.sheetnames == right.sheetnames
        elif kind == "check_cell":
            book, _, path, name = select(rule["sheet_idx"])
            passed = True
            for prop, check in rule["props"].items():
                value = cached_cell_value(path, name, rule["coordinate"]) if prop == "value" else cell_style(book[name][rule["coordinate"]], prop)
                passed = passed and getattr(operator, check["method"])(value, check["ref"])
        elif kind == "zoom":
            book, _, _, name = select(rule["sheet_idx"])
            passed = getattr(operator, rule["method"])(book[name].sheet_view.zoomScale or 100, rule["ref"])
        else:
            x, xd, xp, xn = select(rule["sheet_idx0"])
            y, yd, yp, yn = select(rule["sheet_idx1"])
            if xn not in x.sheetnames or yn not in y.sheetnames:
                return 0
            if kind == "sheet_data":
                precision = rule.get("precision", 4)
                passed = pd.read_excel(xd, xn).round(precision).equals(pd.read_excel(yd, yn).round(precision))
            elif kind == "freeze":
                passed = x[xn].freeze_panes == y[yn].freeze_panes
            elif kind == "chart":
                passed = chart_projection(x[xn], rule.get("chart_props", [])) == chart_projection(y[yn], rule.get("chart_props", []))
            elif kind == "pivot_table":
                passed = pivot_projection(x[xn], rule.get("pivot_props", [])) == pivot_projection(y[yn], rule.get("pivot_props", []))
            elif kind == "style":
                passed = styles(x[xn], xp, rule.get("props", [])) == styles(y[yn], yp, rule.get("props", []))
            elif kind == "sheet_print":

                def printed(path, name, ignore_case):
                    with open(path.rsplit(".", 1)[0] + "-" + name + ".csv", encoding="utf-8") as source:
                        lines = list(itertools.dropwhile(lambda line: not line, (s.strip() for s in reversed(source.read().splitlines()))))
                    return [line.lower() for line in lines] if ignore_case else lines

                passed = printed(xp, xn, rule.get("ignore_case", False)) == printed(yp, yn, rule.get("ignore_case", False))
            else:
                raise BlockedRule("table_subrule_not_implemented:" + kind)
        if not passed:
            return 0
    return 1


def metric(name, a, b, options):
    if options and name not in {"compare_docx_files", "check_tabstops", "compare_zip_files", "compare_table"}:
        raise TypeError("Reference format metric does not accept options")
    if name == "compare_pdfs":
        fitz, fuzz = optional("fitz"), optional("rapidfuzz.fuzz")
        left, right = (a, b) if type(b) is list else ([a], [b])
        total = 0
        for x, y in zip(left, right, strict=False):
            if not x or not y:
                continue
            try:
                with fitz.open(x) as first, fitz.open(y) as second:
                    tx = "".join(page.get_text() for page in first).strip()
                    ty = "".join(page.get_text() for page in second).strip()
                total += fuzz.ratio(tx, ty) / 100
            except (ValueError, fitz.FileDataError):
                continue
        return total / len(right)
    if name in DOC_METRICS:
        return document_metric(name, a, b, options)
    if name == "compare_table":
        return table_metric(a, b, options)
    if name == "compare_zip_files":
        if not a:
            return 0
        with zipfile.ZipFile(a) as left, zipfile.ZipFile(b) as right:
            if set(left.namelist()) != set(right.namelist()):
                return 0
            for filename in set(left.namelist()):
                x, y = left.read(filename), right.read(filename)
                if filename.lower().endswith(".pdf"):
                    reader = optional("PyPDF2").PdfReader
                    tx = "".join(p.extract_text() for p in reader(BytesIO(x)).pages)
                    ty = "".join(p.extract_text() for p in reader(BytesIO(y)).pages)
                    if SequenceMatcher(None, tx, ty).ratio() < 0.95:
                        return 0
                elif x != y:
                    return 0
        return 1
    raise BlockedRule("format_metric_not_implemented:" + name)
