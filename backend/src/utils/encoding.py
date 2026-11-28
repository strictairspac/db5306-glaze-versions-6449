import hashlib
import json


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True,
                      allow_nan=False).encode('utf-8')


def canonical_chunks(value):
    """Yield the same bytes as canonical() without materialising the whole document."""
    if value is None:
        yield b'null'
    elif value is True:
        yield b'true'
    elif value is False:
        yield b'false'
    elif isinstance(value, str):
        yield json.dumps(value, ensure_ascii=False).encode('utf-8')
    elif isinstance(value, int):
        yield str(value).encode('ascii')
    elif isinstance(value, float):
        yield json.dumps(value, ensure_ascii=False, allow_nan=False).encode('ascii')
    elif isinstance(value, (list, tuple)):
        yield b'['
        for index, item in enumerate(value):
            if index:
                yield b','
            yield from canonical_chunks(item)
        yield b']'
    elif isinstance(value, dict):
        yield b'{'
        for index, key in enumerate(sorted(value)):
            if not isinstance(key, str):
                raise TypeError('canonical JSON object keys must be strings')
            if index:
                yield b','
            yield json.dumps(key, ensure_ascii=False).encode('utf-8')
            yield b':'
            yield from canonical_chunks(value[key])
        yield b'}'
    else:
        raise TypeError(f'cannot serialise {type(value).__name__} as canonical JSON')


def canonical_sha256(value):
    digest = hashlib.sha256()
    for chunk in canonical_chunks(value):
        digest.update(chunk)
    return digest.hexdigest()
