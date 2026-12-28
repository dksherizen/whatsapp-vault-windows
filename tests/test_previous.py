import pytest
from contextlib import closing
from whatsapp_vault.db import VaultDB
from whatsapp_vault.previous import import_previous
from checks.beta_matrix import seed, check

def test_migration(tmp_path):
    with closing(VaultDB(tmp_path/'old'/'vault.db')) as a,closing(VaultDB(tmp_path/'new'/'vault.db')) as b:
        seed(a,0,340,4)
        a.set_setting('sync_folder','private')
        a.set_setting('enrich_api_key','do not copy')
        a.upsert_chat('111',title='empty')
        result=import_previous(b,a.db_path.parent)
        assert result['chats']==2 and result['messages']==340
        assert not b.get_setting('sync_folder') and not b.get_setting('enrich_api_key')
        with pytest.raises(ValueError):import_previous(b,a.db_path.parent)
        check(a,340,4)
        check(b,340,4)

def test_damaged_source(tmp_path):
    with closing(VaultDB(tmp_path/'old'/'vault.db')) as a,closing(VaultDB(tmp_path/'new'/'vault.db')) as b:
        seed(a,0,240,3)
        next(a.media_store.root.rglob('*.txt')).write_bytes(b"bad")
        with pytest.raises(ValueError):import_previous(b,a.db_path.parent)
        assert b.beta_coverage()["messages"]==0



def test_migrated_vault_roundtrip(tmp_path):
    from whatsapp_vault.cloud_sync import connect_beta, sync_with_shared_folder
    drive=tmp_path/"drive"
    drive.mkdir()
    with closing(VaultDB(tmp_path/'old'/'vault.db')) as a,closing(VaultDB(tmp_path/'new'/'vault.db')) as b,closing(VaultDB(tmp_path/'work'/'vault.db')) as c:
        seed(a,0,3300,33)
        a.upsert_chat('111',title='empty')
        import_previous(b,a.db_path.parent)
        connect_beta(b,str(drive))
        assert sync_with_shared_folder(b,drive).messages_pushed==3300
        connect_beta(c,str(drive))
        assert sync_with_shared_folder(c,drive).messages_pulled==3300
        assert len(c.list_chats(limit=None))==2
        check(c,3300,33)
        assert not sync_with_shared_folder(c,drive).messages_pulled


def test_existing_destination_and_private_settings(tmp_path):
    with closing(VaultDB(tmp_path/"old"/"vault.db")) as a,closing(VaultDB(tmp_path/"new"/"vault.db")) as b:
        seed(a,0,11,1)
        seed(b,10,13,0)
        with pytest.raises(ValueError,match="empty"):
            import_previous(b,a.db_path.parent)
        assert b.beta_coverage()["messages"]==3
        assert not list(b.media_store.root.rglob("*.txt"))
        check(a,11,1)


def test_one_time_import_http(tmp_path, monkeypatch):
    from whatsapp_vault.config import VaultConfig
    from whatsapp_vault.server import VaultHTTPServer, VaultApp
    from http.client import HTTPConnection
    import json, threading
    with closing(VaultDB(tmp_path/"old"/"vault.db")) as a:
        seed(a,0,11,1)
        a.set_sync_filter(mode="selected",allowed_chat_ids=[])
        monkeypatch.setattr("whatsapp_vault.previous.previous_root",lambda:a.db_path.parent)
        with closing(VaultApp(VaultConfig(tmp_path/"new"))) as app, VaultHTTPServer(app) as http:
            t=threading.Thread(target=http.serve_forever,daemon=True)
            t.start()
            def post(data):
                with closing(HTTPConnection("127.0.0.1",http.bound_port,timeout=20)) as c:
                    c.request("POST","/api/import/previous-vault",json.dumps(data),{"X-Vault-Token":app.token,"Content-Type":"application/json"})
                    response=c.getresponse()
                    return response.status,json.load(response)
            try:
                assert post({})[0]==400
                assert post({"confirm":True,"path":"other"})[0]==400
                status, data=post({"confirm":True})
                assert status==200 and data["messages"]==11
                assert post({"confirm":True})[0]==400
                assert app.db.get_effective_sync_chat_ids()==set()
                assert not app.db.get_setting("sync_folder")
                check(app.db,11,1)
                check(a,11,1)
            finally:
                http.shutdown()
                t.join(3)
