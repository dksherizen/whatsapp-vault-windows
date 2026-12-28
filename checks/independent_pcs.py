"""Independent processes, disposable vaults, deliberately delayed delivery."""
import multiprocessing as mp
from pathlib import Path
import hashlib
import shutil
import sys
import tempfile
from time import perf_counter
from contextlib import closing

from checks.beta_matrix import seed, check
from whatsapp_vault.cloud_sync import connect_beta, push_to_shared_folder, sync_with_shared_folder, MARKER
from whatsapp_vault.db import VaultDB


def worker(db_path, folder, start, barrier):
    with closing(VaultDB(db_path)) as db:
        db.set_setting("machine_id", "sample"+str(start))
        connect_beta(db,str(folder))
        seed(db,start,start+1000,16)
        barrier.wait(timeout=90)
        result=push_to_shared_folder(db,folder)
        assert result['messages_pushed']==1000 and not result['messages_deferred']


def run(base, drive):
    drive.mkdir()
    with closing(VaultDB(base/'new'/'vault.db')) as fresh:
        connect_beta(fresh,str(drive))
    pcs=[base/str(i)/'vault.db' for i in range(3)]
    barrier=mp.Barrier(3)
    children=[mp.Process(target=worker,args=(db,drive,n*500,barrier)) for n,db in enumerate(pcs)]
    start=perf_counter()
    for child in children:child.start()
    for child in children:
        child.join(timeout=200)
        assert child.exitcode==0,child.exitcode
    print("3 concurrent Python processes with setup and seed",round(perf_counter()-start,2))
    originals={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in drive.rglob('*') if p.is_file()}
    assert len(originals)==20
    for path in [*pcs,base/'new'/'vault.db']:
        with closing(VaultDB(path)) as db:
            report=sync_with_shared_folder(db,drive)
            assert not report.bundles_pending
            check(db,2000,16)
            assert not sync_with_shared_folder(db,drive).messages_pulled
            print("restored",report.messages_pulled)
    with closing(VaultDB(pcs[1])) as db:
        seed(db,2000,2011,0)
        assert sync_with_shared_folder(db,drive).messages_pushed==11
    for path in [*pcs,base/'new'/'vault.db']:
        with closing(VaultDB(path)) as db:
            sync_with_shared_folder(db,drive)
            check(db,2011,16)
    assert all(hashlib.sha256(p.read_bytes()).hexdigest()==v for p,v in originals.items())
    for direction in [False,True]:
        remote=base/('replica'+str(direction))
        remote.mkdir()
        shutil.copyfile(drive/MARKER,remote/MARKER)
        bundles=sorted((drive/'bundles').glob("*.json.gz"),reverse=direction)
        assert len(bundles)==4
        (remote/'bundles').mkdir()
        with closing(VaultDB(base/('offline'+str(direction))/'vault.db')) as db:
            connect_beta(db,str(remote))
            for bundle in bundles:
                shutil.copyfile(bundle,remote/'bundles'/bundle.name)
                sync_with_shared_folder(db,remote)
            assert sync_with_shared_folder(db,remote).bundles_pending>0
            shutil.copytree(drive/'media',remote/'media',dirs_exist_ok=True)
            assert not sync_with_shared_folder(db,remote).bundles_pending
            check(db,2011,16)
    print("PASS independent processes, same files unchanged, +11, delayed delivery in both orders")
    print("bundles",sorted((x.name,x.stat().st_size) for x in (drive/'bundles').glob('*.gz')))


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        run(base,Path(sys.argv[1]) if len(sys.argv)>1 else base/'shared')
