import json
import re

from .utils.read_db import get_table_creation_statements, get_rows_from_all_tables, \
    get_table_and_column_comments


def get_db_info_prompt(engine, simple=False, example=False, tables=None, selected_fields=None):
    data_prompt = """
Here is the structure of the database:
"""
    data_prompt += "\n```sql\n"+str(get_table_creation_statements(engine, tables, simple, selected_fields))+"\n```\n"
    table_comments, column_comments = get_table_and_column_comments(engine, tables, selected_fields)
    if table_comments:
        data_prompt += "\nTable comments:\n"
        for tname, tcomment in table_comments.items():
            data_prompt += f"- {tname}: {tcomment}\n"
    if column_comments:
        data_prompt += "\nColumn comments:\n"
        for tname, ccols in column_comments.items():
            for cname, ccomment in ccols.items():
                data_prompt += f"- {tname}.{cname}: {ccomment}\n"
    if example:
        data_prompt += """
Here is data samples(just samples, do not mock any data):
"""
        data_prompt += str(get_rows_from_all_tables(engine, tables, 1, selected_fields))

    other_info = """
    Use MySql Dialect.
    """
    data_prompt += other_info
    return data_prompt


def parse_selected_fields_json(txt):
    from utils.json_parse import parse_json
    result = parse_json(txt)
    if result is not None:
        return result
    try:
        match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', txt, re.DOTALL)
        if match:
            return json.loads(match.group())
    except Exception:
        pass
    return None
