from rewind.state import load_manifest, read_pos, resync, save_manifest, write_pos


def test_pos_defaults_to_zero_and_roundtrips(tmp_path):
    assert read_pos(tmp_path) == 0
    write_pos(tmp_path, 4)
    assert read_pos(tmp_path) == 4


def test_manifest_roundtrip_and_missing_is_empty(tmp_path):
    assert load_manifest(tmp_path) == {}
    recs = {"a": {"_id": "a", "path": "filed/x"}}
    save_manifest(tmp_path, recs)
    assert load_manifest(tmp_path) == recs
    assert not list((tmp_path / "state").glob("*.tmp"))


def test_resync_wipes_then_upserts_in_chunks_of_90(tmp_path):
    calls = []

    class Mem:
        def delete_all(self):
            calls.append("delete_all")

        def upsert(self, records):
            calls.append(len(records))

    save_manifest(tmp_path, {f"d{i}": {"_id": f"d{i}"} for i in range(200)})
    assert resync(tmp_path, Mem()) == 200
    assert calls == ["delete_all", 90, 90, 20]
