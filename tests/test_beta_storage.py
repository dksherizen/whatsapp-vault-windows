import shutil
import pytest
from whatsapp_vault.cloud_sync import connect_beta, sync_with_shared_folder as sync, push_to_shared_folder as push, MARKER
from whatsapp_vault.db import VaultDB
from checks.beta_matrix import seed, check

@pytest.fixture
def network(tmp_path):
    a,b=[VaultDB(tmp_path/p/'vault.db') for p in ('A','B')]
    drive=tmp_path/'cloud'
    drive.mkdir()
    try:
        yield a,b,drive
    finally:
        a.close()
        b.close()

def test_beta_guardrails(network):
    a,b,d=network
    (d/'unrelated').write_text('protected')
    with pytest.raises(ValueError):connect_beta(a,str(d))
    assert (d/'unrelated').read_text()=='protected'
    with pytest.raises(ValueError):connect_beta(a,str(a.db_path.parent))
    assert not a.get_setting('sync_folder')

def test_beta_disconnect_and_wrong_drive(network):
    a,b,d=network
    connect_beta(a,str(d))
    seed(a,0,8,0)
    sync(a,d)
    old=d.rename(d.with_name('offline'))
    with pytest.raises(ValueError):sync(a,d)
    assert not d.exists()
    d.mkdir()
    connect_beta(b,str(d))
    with pytest.raises(ValueError):sync(a,d)
    assert not (d/'bundles').exists()
    connect_beta(a,'')
    assert not a.get_setting('sync_folder')
    connect_beta(a,str(old))
    check(a,8,0)
    assert not (old/'ai-archive').exists()

@pytest.mark.parametrize('order',['media-last','media-bad','bundle-cut','media-first'])
def test_beta_reordered_delivery(network,order):
    a,b,d=network
    connect_beta(a,str(d))
    seed(a,0,32,1)
    push(a,d)
    other=d.with_name('other')
    other.mkdir()
    shutil.copyfile(d/MARKER,other/MARKER)
    connect_beta(b,str(other))
    bundle=next((d/'bundles').glob('*.gz'))
    blob=next((d/'media').rglob('*.txt'))
    for f in (bundle,blob):
        t=other/f.relative_to(d)
        t.parent.mkdir(parents=True,exist_ok=True)
        if order=='media-last' and f==blob or order=='media-first' and f==bundle:continue
        if order=='bundle-cut' and f==bundle or order=='media-bad' and f==blob:t.write_bytes(b'broken')
        else:shutil.copyfile(f,t)
    trial=sync(b,other)
    assert trial.bundles_pending==int(order!='media-first')
    for f in (bundle,blob):shutil.copyfile(f,other/f.relative_to(d))
    assert sync(b,other).bundles_pending==0
    check(b,32,1)
    assert sync(b,other).messages_pulled==0

def test_beta_preserves_existing_on_disconnect(network):
    a,b,d=network
    connect_beta(a,str(d))
    seed(a,0,10,1)
    sync(a,d)
    before={p:p.read_bytes() for p in d.rglob('*') if p.is_file()}
    connect_beta(a,'')
    assert all(p.read_bytes()==v for p,v in before.items())
    check(a,10,1)



@pytest.mark.parametrize("reverse",[False,True])
def test_same_id_different_offline_edits_are_retained(network,reverse):
    a,b,d=network
    for peer,body in ((a,"red"),(b,"blue")):
        connect_beta(peer,str(d))
        peer.insert_message(chat_jid="123",external_id="shared",timestamp=1700,body=body)
    order=[b,a] if reverse else [a,b]
    for peer in order:push(peer,d)
    for peer in order*2:sync(peer,d)
    for peer,local,remote in ((a,"red","blue"),(b,"blue","red")):
        assert peer.sync_conflict_count()==1
        row,=peer.conflict_samples()
        assert row["local_body"]==local and row["incoming"]["body"]==remote
        assert peer._conn.execute("select count(*) from messages").fetchone()[0]==1

def test_persistent_and_transient_windows_lock(network,monkeypatch):
    from whatsapp_vault import cloud_sync as cloud
    a,b,d=network
    for p in (a,b):connect_beta(p,str(d))
    seed(a,0,12,1)
    real=cloud._copy_blob_once
    attempts=[]
    def busy(*args,**kwargs):
        attempts.append(1)
        if len(attempts)<=8:raise PermissionError("busy")
        return real(*args,**kwargs)
    monkeypatch.setattr(cloud,"_copy_blob_once",busy)
    monkeypatch.setattr(cloud.time,"sleep",lambda _:None)
    result=push(a,d)
    assert result["messages_deferred"]==1 and result["messages_pushed"]==11
    assert a.count_unpushed_messages()==1
    assert push(a,d)["messages_pushed"]==1 and len(attempts)==9
    sync(b,d)
    check(b,12,1)

def test_restart_between_publication_and_record(network,monkeypatch):
    a,b,d=network
    for p in (a,b):connect_beta(p,str(d))
    seed(a,0,50,1)
    def crash(**kwargs):raise RuntimeError("power loss")
    monkeypatch.setattr(a,"record_bundle",crash)
    with pytest.raises(RuntimeError):push(a,d)
    assert a.count_unpushed_messages()==50
    from contextlib import closing
    path=a.db_path
    a.close()
    with closing(VaultDB(path)) as restarted:
        sync(restarted,d)
        check(restarted,50,1)
    sync(b,d)
    check(b,50,1)
    assert sync(b,d).messages_pulled==0

def test_recover_frozen_copy_after_later_changes(network):
    a,b,d=network
    connect_beta(a,str(d))
    seed(a,0,120,2)
    push(a,d)
    offline=shutil.copytree(d,d.with_name("frozen"))
    seed(a,120,220,3)
    push(a,d)
    connect_beta(b,str(offline))
    sync(b,offline)
    check(b,120,2)
    connect_beta(b,"")
    connect_beta(b,str(d))
    sync(b,d)
    check(b,220,3)
    check(a,220,3)

def test_beta_catchup_boundary_privacy_and_gaps(network):
    from datetime import datetime, timezone
    from whatsapp_vault.ai_archive import build_ai_archive
    a,b,d=network
    for p in (a,b):connect_beta(p,str(d))
    cid=a.upsert_chat("123",title="Project")
    empty=a.upsert_chat("789",title="No messages")
    t=datetime(2026,1,1,tzinfo=timezone.utc).timestamp()
    a.insert_message(chat_jid="123",timestamp=t-1,external_id="before",body="Plan 🗓\nsecond line")
    a.insert_message(chat_jid="123",timestamp=t,external_id="after",body="Confirm",reply_to_external_id="before")
    a.insert_message(chat_jid="123",timestamp=t+1,external_id="audio",message_type="audio")
    a.insert_message(chat_jid="999",timestamp=t+2,body="exclude_me")
    a.set_sync_filter(mode="selected",allowed_chat_ids=[cid,empty],name_patterns=[])
    coverage=a.beta_coverage()
    assert coverage["messages"]==3 and coverage["nonempty"]==1 and coverage["cutoff"]==t+1
    assert coverage["unlinked"]==coverage["untranscribed"]==1
    out=a.db_path.parent/"ai-archive"
    report=build_ai_archive(a,out)
    assert report.messages_indexed==3 and report.months_total==2
    files="".join(p.read_text(encoding="utf-8-sig") for p in out.rglob("*.csv"))
    assert "exclude_me" not in files and "Confirm" in files and "second line" in files
    sync(a,d)
    sync(b,d)
    assert b.beta_coverage()["messages"]==3
    assert b._conn.execute("select reply_to_external_id from messages where body='Confirm'").fetchone()[0]=="before"
    assert not (d/"ai-archive").exists()


def test_exclusive_publication_does_not_replace_another_pc(tmp_path):
    from whatsapp_vault.cloud_sync import _atomic_write_bundle
    original=tmp_path/"immutable.json.gz"
    original.write_bytes(b"first copy")
    with pytest.raises(FileExistsError):_atomic_write_bundle(original,{"n":2})
    assert original.read_bytes()==b"first copy"
    assert list(tmp_path.iterdir())==[original]

def test_scope_change_prunes_old_local_view(network):
    from whatsapp_vault.ai_archive import build_ai_archive
    a,b,d=network
    first=a.upsert_chat("123",title="Work")
    a.insert_message(chat_jid="123",timestamp=1700,body="public_word")
    a.insert_message(chat_jid="456",timestamp=1720,body="excluded_word")
    out=a.db_path.parent/"ai-archive"
    assert build_ai_archive(a,out,automatic=True).messages_indexed==2
    a.set_sync_filter(mode="selected",allowed_chat_ids=[first],name_patterns=[])
    assert build_ai_archive(a,out,automatic=True).messages_indexed==1
    assert not any(b"excluded_word" in p.read_bytes() for p in out.rglob("*") if p.is_file())
    assert a._conn.execute("select count(*) from messages").fetchone()[0]==2


@pytest.mark.parametrize("permanent",[False,True])
def test_export_waits_briefly_for_directory_and_never_replaces(network, monkeypatch, permanent):
    from pathlib import Path
    from whatsapp_vault import ai_archive as archive
    a,b,d=network
    seed(a,0,11,1)
    first=Path(archive.create_ai_folder(a)["target_dir"])
    original=(first/"index.json").read_bytes()
    rename=Path.rename
    attempts=[]
    def locked(root,dest):
        if root.name=="folder":
            attempts.append(1)
            if permanent or len(attempts)<3:raise PermissionError("locked")
        return rename(root,dest)
    monkeypatch.setattr(Path,"rename",locked)
    monkeypatch.setattr(archive.time,"sleep",lambda _:None)
    if permanent:
        with pytest.raises(PermissionError):archive.create_ai_folder(a,include_media=True)
        assert list(first.parent.iterdir())==[first] and len(attempts)==5
    else:
        other=Path(archive.create_ai_folder(a,include_media=True)["target_dir"])
        assert other!=first and len(attempts)==3 and other.exists()
    assert (first/"index.json").read_bytes()==original
    check(a,11,1)


def test_shutdown_waits_for_import_and_active_posts(monkeypatch):
    from types import SimpleNamespace as Obj
    import threading
    from whatsapp_vault import __main__ as main
    waits=[]
    def idle():
        if len(waits)<2:raise RuntimeError("busy")
    app=Obj(active_posts=1,request_lock=threading.Lock(),enrich_manager=Obj(worker=None),
            usb_auto=Obj(lock=threading.Lock(),stop=threading.Event()),usb_manager=Obj(_check_idle=idle))
    def step(t):
        waits.append(t)
        app.active_posts=0
    monkeypatch.setattr(main.time,"sleep",step)
    main._finish_writes(app)
    assert len(waits)==2 and app.usb_auto.stop.is_set()


@pytest.mark.skipif(__import__("sys").platform!="win32",reason="Windows native launcher")
def test_backend_exits_after_synthetic_launcher_crash(tmp_path):
    import subprocess,sys
    code="""
import os,sys,time,subprocess,pathlib
import _winapi as win
root=pathlib.Path(sys.argv[1])
ready=root/'ready'
child=subprocess.Popen([sys.executable,'-B','-m','whatsapp_vault','--no-browser',
    '--desktop-pid',str(os.getpid()),'--data-dir',str(root/'profile'),'--print-url-file',str(ready)],
    creationflags=subprocess.CREATE_NO_WINDOW,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
(root/'child').write_text(str(child.pid))
for i in range(160):
    if ready.is_file():break
    assert child.poll() is None
    time.sleep(.1)
assert ready.is_file()
while not (root/'quit').exists():time.sleep(.05)
"""
    import _winapi as win
    import time
    proc=subprocess.Popen([sys.executable,"-B","-c",code,str(tmp_path)],creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        for i in range(180):
            if (tmp_path/"ready").is_file():break
            assert proc.poll() is None
            time.sleep(.1)
        assert (tmp_path/"ready").is_file()
        handle=win.OpenProcess(win.SYNCHRONIZE,False,int((tmp_path/"child").read_text()))
        try:
            (tmp_path/"quit").touch()
            assert proc.wait(timeout=6)==0
            assert win.WaitForSingleObject(handle,12000)==win.WAIT_OBJECT_0
        finally:
            win.CloseHandle(handle)
    finally:
        (tmp_path/"quit").touch(exist_ok=True)
        proc.wait(timeout=20)


def test_desktop_quit_requires_confirmation_and_stops_accepting_work(tmp_path):
    from contextlib import closing
    from http.client import HTTPConnection
    from threading import Thread
    from whatsapp_vault.config import VaultConfig
    from whatsapp_vault.server import VaultApp, VaultHTTPServer
    from unittest.mock import patch

    with patch("whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None), \
            closing(VaultApp(VaultConfig(tmp_path))) as app, VaultHTTPServer(app) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def quit_request(body, token):
            with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=5)) as client:
                client.request("POST", "/api/desktop/quit", body,
                               {"Origin": f"http://127.0.0.1:{server.bound_port}", "X-Vault-Token": token, "Content-Type": "application/json"})
                return client.getresponse().status

        try:
            app.desktop_attached = True
            assert quit_request('{"confirm":true}', "wrong") == 401
            assert quit_request('{}', app.token) == 400
            assert worker.is_alive()
            assert quit_request('{"confirm":true}', app.token) == 200
            worker.join(5)
            assert not worker.is_alive() and app.usb_auto.stop.is_set()
        finally:
            server.shutdown()


def save_location(db, folder):
    from whatsapp_vault.cloud_sync import inspect_destination
    review = inspect_destination(db, str(folder))
    connect_beta(db, str(folder), reviewed=review)


def test_one_location_two_pcs_and_change(network):
    a, b, folder = network
    seed(a, 0, 12, 1)
    save_location(a, folder)
    sync(a, folder)
    save_location(b, folder)
    sync(b, folder)
    check(b, 12, 1)
    assert len(list((folder / "Chats").glob("*/INDEX.md"))) == 2
    seed(b, 12, 14, 0)
    sync(b, folder)
    sync(a, folder)
    check(a, 14, 1)
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    other = folder.with_name("local")
    other.mkdir()
    save_location(a, other)
    assert sync(a, other).messages_pushed == 14
    assert sync(a, other).messages_pushed == 0
    assert all(p.read_bytes() == original for p, original in before.items())
    assert not list(other.rglob("vault.db"))
    assert any(b"Test message 13" in p.read_bytes() for p in other.rglob("*.csv"))


def test_cancel_race_and_switch_rollback(network):
    from whatsapp_vault.cloud_sync import inspect_destination
    import sqlite3
    a, b, folder = network
    save_location(a, folder)
    seed(a, 0, 7, 0)
    sync(a, folder)
    other = folder.with_name("other")
    other.mkdir()
    review = inspect_destination(a, str(other))
    assert not list(other.iterdir())
    save_location(b, other)
    with pytest.raises(ValueError, match="changed"):
        connect_beta(a, str(other), reviewed=review)
    with pytest.raises(ValueError):
        save_location(a, folder / "media")
    a._conn.execute("""CREATE TRIGGER fail_change BEFORE INSERT ON settings
                       WHEN NEW.key='sync_folder' BEGIN SELECT RAISE(ABORT,'full'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        save_location(a, other)
    assert a.get_setting("sync_folder") == str(folder)
    assert sync(a, folder).messages_pushed == 0
    check(a, 7, 0)


def test_readable_retry_and_privacy(network, monkeypatch):
    from whatsapp_vault import ai_archive
    a, _, folder = network
    seed(a, 0, 2, 0)
    cid = a.get_sync_filter()["effective_chat_ids"][0]
    a.insert_message(chat_jid="hidden", body="Excluded secret", timestamp=1730000000)
    a.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    save_location(a, folder)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("full")
        patch.setattr(ai_archive, "build_ai_archive", fail)
        with pytest.raises(OSError):
            sync(a, folder)
    assert a.get_setting("readable_pending") == "1"
    assert not a.get_setting("folder_last_success")
    assert sync(a, folder).messages_pushed == 0
    assert a.get_setting("readable_pending") == "0"
    assert all(b"Excluded secret" not in p.read_bytes() for p in (folder / "Chats").rglob("*") if p.is_file())
    assert sync(a, folder).ai_archive_files_written == 0
