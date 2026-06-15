# Minimal imageio hook - bypasses the problematic collect_submodules call
# that crashes under Python 3.13 in isolated subprocess
from PyInstaller.utils.hooks import collect_data_files, copy_metadata

datas = collect_data_files('imageio')
datas += copy_metadata('imageio')

hiddenimports = [
    'imageio_ffmpeg',
    'imageio.plugins.ffmpeg',
    'imageio.plugins._freeimage',
    'imageio.plugins._pillow',
]
