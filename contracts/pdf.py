"""Render the frozen agreement, without fetching remote assets or recalculating terms."""
from html import escape
from io import BytesIO

import html5lib
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.enums import TA_LEFT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle


def build_signed_contract_pdf(contract):
    if not contract.is_signed or not contract.signed_date:
        raise ValueError('Only signed contracts can be downloaded.')
    styles = getSampleStyleSheet()
    styles['BodyText'].fontSize = 9
    styles['BodyText'].leading = 13
    styles['BodyText'].alignment = TA_LEFT
    story = [Paragraph('Signed loan agreement', styles['Title'])]
    for label, value in (
        ('Contract', contract.id), ('Loan', contract.loan_id),
        ('Agreement version', contract.agreement_version),
        ('Signed by', contract.typed_name), ('Email', contract.signer_email),
        ('Signed at', contract.signed_date.isoformat()),
    ):
        story.append(Paragraph(escape(f'{label}: {value}'), styles['BodyText']))
    story.append(Spacer(1, 16))
    root = html5lib.parseFragment(contract.agreement_text, namespaceHTMLElements=False)

    def paragraph(text, style='BodyText'):
        if text.strip():
            story.append(Paragraph(escape(text.strip()), styles[style]))

    def visit(node):
        tag = node.tag
        if tag in ('style', 'script', 'head'):
            return
        if tag == 'table':
            rows = []
            for row in node.iter('tr'):
                rows.append([Paragraph(escape(' '.join(cell.itertext())), styles['BodyText'])
                             for cell in row if cell.tag in ('td', 'th')])
            rows = [row for row in rows if row]
            if rows:
                columns = max(map(len, rows))
                rows = [row + [''] * (columns - len(row)) for row in rows]
                table = Table(rows, colWidths=[468 / columns] * columns, repeatRows=1)
                table.setStyle(TableStyle([
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('GRID', (0, 0), (-1, -1), 0.3, colors.lightgrey),
                    ('BACKGROUND', (0, 0), (-1, 0), colors.whitesmoke),
                ]))
                story.extend([Spacer(1, 8), table, Spacer(1, 8)])
            return
        if tag in ('p', 'li', 'h1', 'h2', 'h3', 'h4'):
            paragraph(' '.join(node.itertext()), 'Heading2' if tag.startswith('h') else 'BodyText')
            return
        paragraph(node.text or '')
        for child in node:
            visit(child)
            paragraph(child.tail or '')

    visit(root)
    story.append(Spacer(1, 16))
    paragraph('Electronic signature confirmations', 'Heading2')
    for label, accepted in (
        ('Terms', contract.accepted_terms), ('Credit check', contract.accepted_credit_check),
        ('Banking review', contract.accepted_banking_review),
        ('Electronic signature', contract.accepted_electronic_signature),
    ):
        paragraph(f'{label}: {"Accepted" if accepted else "Not accepted"}')
    output = BytesIO()
    SimpleDocTemplate(output, title='Signed loan agreement',
                      leftMargin=72, rightMargin=72).build(story)
    return output.getvalue()
