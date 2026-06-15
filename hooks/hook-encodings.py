# -*- coding: utf-8 -*-
"""
Custom hook for 'encodings' module.
Bypasses collect_submodules() which crashes the isolated subprocess on Python 3.13.
PyInstaller needs encodings available at runtime but does not need ALL submodules
collected at analysis time — they are found on-demand via the standard mechanism.
"""
hiddenimports = [
    'encodings.ascii',
    'encodings.utf_8',
    'encodings.latin_1',
    'encodings.gbk',
    'encodings.gb2312',
    'encodings.utf_16',
    'encodings.utf_16_le',
    'encodings.utf_16_be',
    'encodings.cp850',
    'encodings.cp1252',
    'encodings.mbcs',
    'encodings.raw_unicode_escape',
    'encodings.unicode_escape',
]
