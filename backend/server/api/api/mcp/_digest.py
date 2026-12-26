import hashlib

import meteorjson
from pydantic import JsonValue

KEY_DIGEST_LENGTH = 16


def digest(*parts: JsonValue) -> str:
    encoded = meteorjson.dumps(parts, option=meteorjson.OPT_SORT_KEYS)
    return hashlib.sha256(encoded).hexdigest()[:KEY_DIGEST_LENGTH]
