# -*- coding: utf-8 -*-
"""
Google Translate in Flowlauncher.

This plugin allows translation using Google Translate and copy it.
"""

import ctypes
from functools import lru_cache
import html
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from flowlauncher import FlowLauncher, FlowLauncherAPI


CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


@lru_cache(maxsize=1)
def _win32_clipboard():
    """Bind Win32 clipboard functions with full 64-bit pointer signatures."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Declare full pointer widths so 64-bit handles are not truncated to c_int.
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    return user32, kernel32


def _raise_last_winerror(fallback_message):
    """Raise the last Win32 error or a fallback OSError."""
    err = ctypes.get_last_error()
    if err:
        raise ctypes.WinError(err)
    raise OSError(fallback_message)


def set_clipboard_text(text, retries=20, delay=0.025):
    """Write UTF-16LE text directly to the Windows clipboard in a single lock."""
    user32, kernel32 = _win32_clipboard()
    # Measure bytes directly so UTF-16 surrogate pairs are never truncated.
    raw = (text or "").encode("utf-16-le") + b"\x00\x00"

    opened = False
    attempts = max(1, retries)
    for attempt in range(attempts):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt < attempts - 1:
            time.sleep(delay)

    if not opened:
        _raise_last_winerror("OpenClipboard failed")

    try:
        if not user32.EmptyClipboard():
            _raise_last_winerror("EmptyClipboard failed")

        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not h_mem:
            _raise_last_winerror("GlobalAlloc failed")

        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            err = ctypes.get_last_error()
            kernel32.GlobalFree(h_mem)
            if err:
                raise ctypes.WinError(err)
            raise OSError("GlobalLock failed")

        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(h_mem)

        # System owns h_mem after SetClipboardData succeeds; free only on failure.
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(h_mem)
            if err:
                raise ctypes.WinError(err)
            raise OSError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def is_lang_code(code):
    """Check if a string looks like an ISO 639-1 language code or locale."""
    if not code:
        return True
    code = code.lower()
    if code == "auto":
        return True
    if len(code) in (2, 3) and code.isalpha():
        return True
    if len(code) == 5 and code[:2].isalpha() and code[2] in ("-", "_") and code[3:].isalpha():
        return True
    return False


def is_valid_lang_spec(spec):
    """Check if the first token is a valid language specification with colon."""
    if ":" not in spec:
        return False
    parts = spec.split(":", 1)
    src, dst = parts[0].strip(), parts[1].strip()
    if not src and not dst:
        return False
    return is_lang_code(src) and is_lang_code(dst)


ENDPOINTS = [
    ("https://translate.googleapis.com/translate_a/single", "dict-chrome-ex"),
    ("https://clients5.google.com/translate_a/single", "dict-chrome-ex"),
    ("https://translate.googleapis.com/translate_a/single", "p"),
]


@lru_cache(maxsize=256)
def translate(to_translate, to_language="en", from_language="auto"):
    """Get translated query from Google Translate API with fallback endpoints."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    }
    last_err = None

    for base_url, client in ENDPOINTS:
        params = urllib.parse.urlencode({
            "client": client,
            "sl": from_language,
            "tl": to_language,
            "dt": "t",
            "q": to_translate
        })
        url = f"{base_url}?{params}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw_data = resp.read().decode("utf-8")
                data = json.loads(raw_data)

            sentences = data[0] if data and len(data) > 0 and data[0] else []
            translated_text = "".join(s[0] for s in sentences if s and s[0])

            detected_lang = from_language
            if len(data) > 2 and data[2]:
                detected_lang = data[2]

            return html.unescape(translated_text), detected_lang
        except Exception as e:
            last_err = e
            continue

    if last_err:
        raise last_err
    return "", from_language


def normalize_language(code):
    return code.lower().replace("_", "-")


def translate_pair(query, first, second):
    """Translate between two configured languages based on Google's detection."""
    first_code, second_code = map(normalize_language, (first, second))
    pair = (first_code, second_code)
    # Short-circuit the most common pair to one request whenever possible.
    if set(pair) == {"en", "zh-cn"}:
        chinese = any("\u3400" <= char <= "\u9fff" for char in query)
        target = "en" if chinese else "zh-CN"
    else:
        target = first

    translation, detected_lang = translate(query, target)
    source = normalize_language(detected_lang)
    matches = [index for index, code in enumerate(pair) if code == source]
    if not matches:
        matches = [index for index, code in enumerate(pair)
                   if code.split("-", 1)[0] == source.split("-", 1)[0]]
    expected = (first, second)[1 - matches[0]] if len(matches) == 1 else first
    if normalize_language(expected) != normalize_language(target):
        translation, detected_lang = translate(query, expected)
    return translation, detected_lang, expected


class GoogTranslate(FlowLauncher):

    @property
    def settings(self):
        if hasattr(self, "rpc_request") and isinstance(self.rpc_request, dict):
            return self.rpc_request.get("settings", {})
        return {}

    def get_default_to_language(self):
        to_lang = (self.settings or {}).get("to_lang", "en")
        if to_lang and isinstance(to_lang, str) and to_lang.strip():
            return to_lang.strip()
        return "en"

    def query(self, query):
        results = []
        raw_query = query.strip()
        default_to_lang = self.get_default_to_language()
        settings = self.settings or {}
        second = (settings.get("alternate_language") or "zh-CN").strip() or "zh-CN"
        auto_pair = (
            settings.get("auto_language_pair") is True
            and normalize_language(default_to_lang) != normalize_language(second)
        )

        if not raw_query:
            default_hint = f"{default_to_lang} <-> {second}" if auto_pair else f"Default target: {default_to_lang}"
            results.append({
                "Title": "Type text to translate",
                "SubTitle": f"Use ':target text' (e.g. :it hello) or 'source:target text'. {default_hint}",
                "IcoPath": "images/gt.png",
                "ContextData": "ctxData"
            })
            return results

        parts = raw_query.split(" ", 1)
        first_word = parts[0]
        from_language = "auto"
        to_language = default_to_lang
        text_to_translate = raw_query

        explicit_languages = is_valid_lang_spec(first_word)
        if explicit_languages:
            lang_parts = first_word.split(":", 1)
            src = lang_parts[0].strip()
            dst = lang_parts[1].strip()
            if src:
                from_language = src
            if dst:
                to_language = dst

            if len(parts) > 1 and parts[1].strip():
                text_to_translate = parts[1].strip()
            else:
                results.append({
                    "Title": f"Translate {from_language} -> {to_language}",
                    "SubTitle": "Type the text to translate...",
                    "IcoPath": "images/gt.png",
                    "ContextData": "ctxData"
                })
                return results

        try:
            if auto_pair and not explicit_languages:
                translation, detected_lang, to_language = translate_pair(
                    text_to_translate, default_to_lang, second
                )
            else:
                translation, detected_lang = translate(
                    text_to_translate, to_language, from_language
                )

            if not translation:
                results.append({
                    "Title": "No translation found",
                    "SubTitle": f"{detected_lang} -> {to_language}: {text_to_translate}",
                    "IcoPath": "images/gt.png",
                    "ContextData": "ctxData"
                })
            else:
                results.append({
                    "Title": f"{to_language}: {translation}",
                    "SubTitle": f"{detected_lang} -> {to_language}: {text_to_translate}",
                    "IcoPath": "images/gt.png",
                    "ContextData": "ctxData",
                    "JsonRPCAction": {
                        "method": "copy_to_clipboard",
                        "parameters": [translation]
                    }
                })
        except urllib.error.HTTPError as e:
            results.append({
                "Title": "Network Error",
                "SubTitle": f"Google Translate HTTP Error {e.code}: {getattr(e, 'reason', e)}",
                "IcoPath": "images/gt.png",
                "ContextData": "ctxData"
            })
        except urllib.error.URLError as e:
            results.append({
                "Title": "Network Error",
                "SubTitle": f"Could not connect to Google Translate: {getattr(e, 'reason', e)}",
                "IcoPath": "images/gt.png",
                "ContextData": "ctxData"
            })
        except Exception as e:
            results.append({
                "Title": "Translation Error",
                "SubTitle": f"{e}",
                "IcoPath": "images/gt.png",
                "ContextData": "ctxData"
            })

        return results

    def copy_to_clipboard(self, text):
        """Copy translated text to the clipboard without triggering host notifications."""
        try:
            set_clipboard_text(text)
        except Exception as e:
            FlowLauncherAPI.show_msg("Clipboard Error", str(e), "images/gt.png")


if __name__ == "__main__":
    GoogTranslate()

