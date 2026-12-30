"""Synthetic sync trials only. Pass a NEW Drive directory for a live trial."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter, process_time
import hashlib, sys, tempfile
from whatsapp_vault.db import VaultDB
from whatsapp_vault.cloud_sync import connect_beta, sync_with_shared_folder as sync, push_to_shared_folder as push

def seed(db,start,end,files):
    jid="10001@s.whatsapp.net"
    cid=db.upsert_chat(jid,title="Sample conversations")
    with db.bulk_write():
        for n in range(start,end):
            sha=None
            if n%100==0 and n//100<files:
                item=db.media_store.store_bytes(("synthetic attachment %d"%n).encode(),original_name="sample.txt",mime_type="text/plain")
                db.register_media(item)
                sha=item.sha256
            db.insert_message(chat_jid=jid,external_id="sample-%d"%n,body="Test message %d"%n,
                    timestamp=1700000000+n,media_sha256=sha,message_type="document" if sha else "text",
                    refresh_chat_stats=False,_prepared_chat_id=cid)
    db.refresh_all_chat_stats()

def check(db,total,files):
    count=0
    for ext,body,sha,ts in db._conn.execute("select external_id,body,media_sha256,timestamp from messages"):
        n=int(ext.split('-')[1])
        assert ts==1700000000+n and 0<=n<total and body=="Test message %d"%n
        if n%100==0 and n//100<files:
            assert sha==hashlib.sha256(("synthetic attachment %d"%n).encode()).hexdigest()
            assert db.media_store.verify_file(db.get_media(sha)['rel_path'],sha)
        else:assert sha is None
        count+=1
    assert count==total and db._conn.execute("select count(distinct external_id) from messages").fetchone()[0]==total
    assert db._conn.execute("pragma integrity_check").fetchone()[0]=='ok'
    assert not db._conn.execute("pragma foreign_key_check").fetchone()

def trial(local,remote,step,files):
    remote.mkdir()
    peers=[VaultDB(local/str(i)/"vault.db") for i in range(4)]
    try:
        for i,p in enumerate(peers):
            p.set_setting("machine_id","demo-"+str(i))
            connect_beta(p,str(remote))
        t=perf_counter()
        for i,p in enumerate(peers[:3]):seed(p,i*step,(i+2)*step,files)
        print("seed seconds",round(perf_counter()-t,2))
        t=perf_counter()
        with ThreadPoolExecutor(3) as pool:
            results=list(pool.map(lambda p:push(p,remote),peers[:3]))
        print("concurrent writes", [r['messages_pushed'] for r in results],"seconds",round(perf_counter()-t,2))
        published = {p.name.removesuffix('.json.gz') for p in (remote/'bundles').glob('*.gz')}
        assert published == set().union(*(p.get_applied_bundle_ids() for p in peers[:3]))
        assert all(r['bundle_id'] in published and r['messages_pushed'] == 2*step for r in results)
        assert len([p for p in (remote/'media').rglob('*') if p.is_file()])==files
        before={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in remote.rglob('*') if p.is_file()}
        for i,p in enumerate(peers):
            t=perf_counter()
            cpu=process_time()
            r=sync(p,remote)
            print(i,"pulled",r.messages_pulled,"pushed",r.messages_pushed,"seconds",round(perf_counter()-t,2),"cpu",round(process_time()-cpu,2))
            assert not r.bundles_pending
            check(p,4*step,files)
        # The per-PC heartbeat advances on every pass. All original data and
        # generated page bytes must remain unchanged on an idle sync.
        statuses = list((remote/'status').glob('PC-*.json'))
        assert len(statuses) == len(peers) and len(list((remote/'Chats').glob('PC-*/index.json'))) == len(peers)
        def stable_files():
            return {p:hashlib.sha256(p.read_bytes()).hexdigest() for p in remote.rglob('*')
                    if p.is_file() and p not in statuses}
        after = stable_files()
        assert before.items() <= after.items()
        for p in peers:
            r=sync(p,remote)
            assert not (r.messages_pulled or r.messages_pushed or r.bundles_pending or r.ai_archive_files_written)
        assert after == stable_files()
        print("PASS 4 databases",step*4,"unique messages",files,"originals",len(before),"stable files")
        seed(peers[2],4*step,4*step+11,0)
        assert sync(peers[2],remote).messages_pushed==11
        for p in peers:sync(p,remote);check(p,step*4+11,files)
        assert all(hashlib.sha256(p.read_bytes()).hexdigest()==v for p,v in before.items())
        print("PASS incremental +11, original files unchanged")
    finally:
        for p in peers:p.close()

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        if len(sys.argv)>1:trial(base,Path(sys.argv[1]),500,16)
        else:trial(base,base/'mirror',50000,2000)
