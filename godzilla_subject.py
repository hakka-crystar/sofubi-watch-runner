"""Conservative product-subject matching, shared with the web list filter."""
import json
from pathlib import Path
import re
import unicodedata

RULES=json.loads(Path(__file__).with_name('godzilla-rules.json').read_text())


def classify_godzilla(title):
    text=unicodedata.normalize('NFKC',str(title or '')).lower()
    text=re.split(RULES['search_tail'],text,maxsplit=1,flags=re.I)[0]
    if re.search(RULES['nonfigure'],text,re.I):
        return 'other'
    for pattern in RULES['contexts']+RULES['films']+[RULES['version_context']]:
        text=re.sub(pattern,' ',text,flags=re.I)
    # Keep the normal Godzilla-only rule, with a narrow exception for the Momoco figure.
    if re.search(RULES['momoco_brand'],text,re.I):
        if re.search(RULES['momoco_other'],text,re.I):
            return 'other'
        text=re.sub(RULES['space_subject'],' ゴジラ ',text,flags=re.I)
    text=re.sub(RULES['compound'],' NON_GODZILLA ',text,flags=re.I)
    positive=re.search(RULES['positive'],text,re.I)
    other=re.search('NON_GODZILLA|'+RULES['other'],text,re.I)
    if not positive:
        return 'other' if other else 'uncertain'
    if other:
        if re.search(RULES['set'],text,re.I) and positive.start()<other.start():
            return 'godzilla_set'
        return 'other' if other.start()<positive.start() else 'uncertain'
    return 'godzilla'
