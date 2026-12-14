import hashlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from contared_api import job_storage as store
from contared_api import direct_reconciliation as direct


class PrivateJobStorageTests(SimpleTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.scope = {"country_code": "SV", "company_id": str(uuid4()), "user_id": str(uuid4())}
        self.job = str(uuid4()); self.folder = self.base / "SV" / self.scope["company_id"] / self.scope["user_id"] / self.job
        (self.folder / "originales").mkdir(parents=True)
        (self.folder / "originales" / "Banco.xlsx").write_bytes(b"fake workbook")
        self.metadata = {"id": self.job, "empresa_id": self.scope["company_id"], "pais_codigo": "SV", "archivos": [{"nombre": "Banco.xlsx"}], "resultado": {"saldo": "100.01"}}
        (self.folder / "metadata.json").write_text(json.dumps(self.metadata))
        self.objects = {}; self.calls = []
        self.settings_override = self.settings(DIRECT_JOB_STORAGE="supabase", DIRECT_RECONCILIATION_STORAGE_DIR=self.base)
        self.settings_override.enable(); self.addCleanup(self.settings_override.disable)
        mock = patch.object(store, "_request", side_effect=self.request); mock.start(); self.addCleanup(mock.stop)
        self.prefix = store._prefix("SV", self.scope["company_id"], self.job)

    def request(self, method, key, *, data=None, missing=False, limit=None):
        self.calls.append((method, key))
        if method == "POST": self.objects[key] = data; return b"{}"
        if method == "DELETE": self.objects.pop(key, None); return b"{}"
        if key not in self.objects:
            if missing: return None
            raise store.StorageUnavailable()
        return self.objects[key]

    def test_restores_originals_result_and_proposals_after_local_disk_is_lost(self):
        (self.folder / "propuestas_ia").mkdir(); (self.folder / "propuestas_ia" / "test.json").write_text('{"estado":"previsualizada"}')
        store.persist(self.folder); shutil.rmtree(self.folder)
        restored = direct._job_path(self.scope, self.job)
        self.assertEqual((restored / "originales" / "Banco.xlsx").read_bytes(), b"fake workbook")
        self.assertEqual(json.loads((restored / "metadata.json").read_text()), self.metadata)
        self.assertTrue((restored / "propuestas_ia" / "test.json").exists())

    def test_manifest_is_last_and_unchanged_content_is_not_uploaded_again(self):
        store.persist(self.folder)
        self.assertEqual(self.calls[-1], ("POST", self.prefix + "/manifest.json"))
        self.calls.clear(); store.persist(self.folder)
        self.assertEqual([x for x in self.calls if x[0] == "POST"], [("POST", self.prefix + "/manifest.json")])

    def test_upload_failure_preserves_previous_remote_manifest(self):
        store.persist(self.folder); old = self.objects[self.prefix + "/manifest.json"]
        (self.folder / "originales" / "Banco.xlsx").write_bytes(b"changed")
        original_request = self.request
        def fail(method, key, **kwargs):
            if method == "POST" and "/objects/" in key: raise store.StorageUnavailable()
            return original_request(method, key, **kwargs)
        with patch.object(store, "_request", side_effect=fail), self.assertRaises(store.StorageUnavailable): store.persist(self.folder)
        self.assertEqual(self.objects[self.prefix + "/manifest.json"], old)

    def test_hash_mismatch_never_publishes_local_cache(self):
        store.persist(self.folder); shutil.rmtree(self.folder)
        key = next(k for k in self.objects if "/objects/" in k); self.objects[key] = b"corrupt"
        with self.assertRaises(store.StorageUnavailable): store.restore(self.scope, self.job, self.folder)
        self.assertFalse(self.folder.exists())

    def test_scope_and_traversal_are_rejected_before_writing(self):
        store.persist(self.folder); manifest_key = self.prefix + "/manifest.json"
        value = json.loads(self.objects[manifest_key]); value["files"][0]["name"] = "../escape"
        self.objects[manifest_key] = json.dumps(value).encode(); shutil.rmtree(self.folder)
        with self.assertRaises(store.StorageUnavailable): store.restore(self.scope, self.job, self.folder)
        self.assertFalse(self.folder.exists())
        with self.assertRaises(store.StorageUnavailable): store._prefix("SV", "../outside", self.job)

    def test_another_company_cannot_restore_the_job(self):
        store.persist(self.folder)
        other = {**self.scope, "company_id": str(uuid4())}
        destination = self.base / "SV" / other["company_id"] / other["user_id"] / self.job
        self.assertFalse(store.restore(other, self.job, destination))
        self.assertFalse(destination.exists())

    def test_mismatched_manifest_identity_is_rejected(self):
        store.persist(self.folder); key = self.prefix + "/manifest.json"
        value = json.loads(self.objects[key]); value["company"] = str(uuid4()); self.objects[key] = json.dumps(value).encode()
        shutil.rmtree(self.folder)
        with self.assertRaises(store.StorageUnavailable): store.restore(self.scope, self.job, self.folder)

    def test_delete_prevents_restore_without_deleting_other_jobs(self):
        store.persist(self.folder); self.objects["another/job/manifest.json"] = b"untouched"
        store.remove(self.folder); shutil.rmtree(self.folder)
        self.assertFalse(store.restore(self.scope, self.job, self.folder))
        self.assertEqual(self.objects["another/job/manifest.json"], b"untouched")

    def test_disabled_mode_has_no_network_side_effect(self):
        with self.settings(DIRECT_JOB_STORAGE="local"):
            store.persist(self.folder); self.assertFalse(store.restore(self.scope, self.job, self.folder)); store.remove(self.folder)
        self.assertEqual(self.calls, [])

    def test_failed_json_backup_rolls_back_local_file(self):
        before = (self.folder / "metadata.json").read_bytes()
        with patch.object(store, "persist_for_file", side_effect=store.StorageUnavailable()), self.assertRaises(store.StorageUnavailable):
            direct._write_json(self.folder / "metadata.json", {**self.metadata, "estado": "finalizado"})
        self.assertEqual((self.folder / "metadata.json").read_bytes(), before)

    def test_locks_and_temporary_files_are_not_persisted(self):
        folder = self.folder / "propuestas_ia"; folder.mkdir(); (folder / "x.lock").write_bytes(b"0"); (folder / "x.tmp").write_bytes(b"temporary")
        store.persist(self.folder)
        names = [f["name"] for f in json.loads(self.objects[self.prefix + "/manifest.json"])["files"]]
        self.assertEqual(set(names), {"metadata.json", "originales/Banco.xlsx"})

    def test_history_listing_can_skip_document_downloads(self):
        shutil.rmtree(self.folder)
        direct._job_path(self.scope, self.job, restore_remote=False)
        self.assertEqual(self.calls, [])
