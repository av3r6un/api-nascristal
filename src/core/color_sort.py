import re


def color_sort_key(code: str) -> bytes:
  """Binary sort key shared by SQLite, MySQL and Python."""
  key = bytearray(b'2' if '#' in code else b'0')
  for part in re.split(r'([0-9]+)', code.strip().casefold()):
    if part.isascii() and part.isdigit():
      digits = (part.lstrip('0') or '0').encode()
      key.extend(b'\x01' + len(digits).to_bytes(2, 'big') + digits)
    else:
      key.extend(part.encode())
  return bytes(key)
