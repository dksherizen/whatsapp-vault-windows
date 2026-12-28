"""Package an isolated private beta. Never include this checkout's profiles or tests in the app."""
from pathlib import Path
import hashlib
import sys
import zipfile
import time

root=Path(__file__).resolve().parents[1]
output=root.parent
runtime=Path(sys.argv[1]).resolve()
assert (runtime/'pythonw.exe').is_file()
app=[root/x for x in ['WhatsAppVaultBeta.exe','version.txt','requirements.txt','BETA.md']]
app+=list((root/'whatsapp_vault').glob('*.py'))+list((root/'whatsapp_vault'/'web').glob('*'))
app+=list(runtime.rglob('*'))
def pack(name,files):
    target=output/name
    with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED,compresslevel=2) as z:
        for p in files:
            if not p.is_file() or '__pycache__' in p.parts or p.suffix.lower() in ('.pyc','.pyo'):continue
            assert p.suffix.lower() not in {'.db','.sqlite','.sqlite3','.sqlite-wal','.sqlite-shm','.csv','.log','.plist','.env','.bak'}
            assert not p.is_symlink() and p.resolve()==p
            dest=p.relative_to(root) if p.is_relative_to(root) else p.relative_to(runtime.parent)
            assert dest.parts[0] not in ('build','.git','.github','media','usb_staging','ai-archive','AI Folders')
            z.write(p,dest)
    with zipfile.ZipFile(target) as z:
        assert len(z.namelist())==len(set(z.namelist())) and z.testzip() is None
        print(name,len(z.namelist()),target.stat().st_size,hashlib.sha256(target.read_bytes()).hexdigest(),flush=True)
        if name.endswith('portable.zip'):
            assert 'WhatsAppVaultBeta.exe' in z.namelist()
            dest=output/'PortableFinal'
            assert not dest.exists()
            z.extractall(dest)
            for f in z.namelist():
                assert (dest/f).read_bytes()==z.read(f)

src=[root/x for x in ['version.txt','BETA.md','README.md','start-windows.bat','build-bundle.ps1','requirements.txt','requirements-dev.txt','pyproject.toml','build-windows.ps1']]
for sub,globs in [('launcher',['*.cs','*.xaml']),('installer',['*.ico','*.nsi']),('tests',['*.py','*.mjs']),('whatsapp_vault',['*.py']),('whatsapp_vault/web',['*'])]:
    for pattern in globs:src+=list((root/sub).glob(pattern))
src+=[root/'checks'/x for x in ('native_smoke.py','native_smoke.ps1','beta_matrix.py','independent_pcs.py','package_private.py')]
pack('Vault-2.0-beta-source.zip',src)
pack('Vault-2.0-beta-portable.zip',app)
print('PASS extraction and byte comparisons')
