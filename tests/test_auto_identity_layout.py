import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_video_auto_scene_provider import N, TREE, Widget, batch_scope, load


def test_selected_master_and_project_context_are_sent_after_conflicting_prompt(tmp_path):
    scope, paths = batch_scope(tmp_path, 1)
    current, ref = tmp_path / "old.png", tmp_path / "master.png"
    current.write_bytes(b"wrong hair"); ref.write_bytes(b"correct hair")
    scope["state"]["project"]["scenes"][0]["image"] = str(current)
    sent = []
    def generate(prompt, refs, folder, name, aspect, api_context=None):
        sent.append((prompt, refs))
        output = folder / "api-result.png"; output.write_bytes(b"new image"); return str(output)
    scope["generate_via_snapgen"] = generate
    make = load(scope, "make_image")
    record = dict(character="ท้าวก่ำกาดำ", reference=str(ref), context={"name": "ท้าวก่ำกาดำ", "ทรงผม": "ผมสั้น (สมมุติ)"}, notes="ผมเกรียนตามเรฟ")
    result = make("keep old curly hair", [str(ref)], tmp_path, "repair", "9:16", board=str(current), identity_repair=record)
    prompt, refs = sent[0]
    assert refs == [str(current), str(ref)]
    assert "Image 2 is the selected MASTER" in prompt
    assert prompt.index("IDENTITY CORRECTION") > prompt.index("STORYBOARD PANEL")
    assert "ผมเกรียนตามเรฟ" in prompt and "ผมสั้น (สมมุติ)" in prompt and "the master wins" in prompt
    assert Path(result).read_bytes() == b"new image" and current.read_bytes() == b"wrong hair"
    with pytest.raises(N.ImageProviderError, match="ยังไม่ได้แนบเรฟ"):
        make("repair", [], tmp_path, "invalid", "9:16", identity_repair=record)
    assert len(sent) == 1


@pytest.mark.parametrize("outcome", ["success", "failure", "stop"])
def test_repair_only_selected_image_and_invalidate_its_clip_after_success(tmp_path, outcome):
    scope, _ = batch_scope(tmp_path, 2)
    project = scope["state"]["project"]
    for i, scene in enumerate(project["scenes"]):
        image, clip = tmp_path / f"old-{i}.png", tmp_path / f"old-{i}.mp4"
        image.write_bytes(f"image-{i}".encode()); clip.write_bytes(b"old clip")
        scene.update(image=str(image), clip=str(clip), motion_image="old digest", seen="old description")
    before = json.loads(json.dumps(project["scenes"]))
    project["done"] = dict(images=True, motion=True, clips=True, video=True)
    scope["state"]["busy"] = False
    scope.update(start_btn=Widget(), bar=Widget(), stage_var=Widget(), detail_var=Widget(), refresh_all=lambda: None,
                 messagebox=SimpleNamespace(showerror=lambda *a, **kw: pytest.fail("unexpected dialog")),
                 threading=SimpleNamespace(Thread=lambda target, **kw: SimpleNamespace(start=target)))
    calls = []
    def make(prompt, refs, folder, name, aspect, **kwargs):
        calls.append((refs, kwargs))
        if outcome == "failure": raise N.ImageProviderError("provider down")
        if outcome == "stop": raise N.Stopped()
        out = tmp_path / "fixed.png"; out.write_bytes(b"fixed"); return str(out)
    scope["make_image"] = make
    record = dict(character="actor", reference=str(tmp_path / "actor.png"), context={"name": "actor"}, notes="fix hair")
    repair = load(scope, "repair_identity")
    repair(0, record)
    assert not scope["state"]["busy"]
    assert project["scenes"][1] == before[1]
    assert all(Path(scene["image"]).read_bytes() == f"image-{i}".encode() for i, scene in enumerate(before))
    assert calls[0][0] == [record["reference"]] and calls[0][1]["board"] == before[0]["image"]
    assert calls[0][1]["identity_repair"]["context"] == {"name": "actor"}
    if outcome == "success":
        scene = project["scenes"][0]
        assert scene["image"] == str(tmp_path / "fixed.png") and "clip" not in scene and "seen" not in scene
        assert scene["image_history"] == [dict(image=before[0]["image"], clip=before[0]["clip"])]
        assert project["done"] == {"images": True}
        restored = json.loads((tmp_path / "project.json").read_text())
        assert restored["scenes"][0]["identity_repair"] == record
    else:
        assert project["scenes"] == before and project["done"]["video"]
        assert project["identity_repairs_pending"]["0"] == record


def test_explicit_repaired_reference_replaces_old_same_character_attachment(tmp_path):
    old, correct, other = [tmp_path / name for name in ("actor.png", "actor_4k.png", "friend.png")]
    for path in (old, correct, other): path.write_bytes(b"ref")
    scope = dict(vars(N), runtime={"img_match_refs_for_text": lambda text: [("actor", str(old)), ("friend", str(other))]},
                 scene_prompt=lambda scene: "actor friend", attachment_folder=lambda: None)
    attachments = load(scope, "attachments_for")
    scene = dict(characters=["actor", "friend"], identity_repair={"character": "actor", "reference": str(correct)})
    assert attachments(scene, limit=None) == [str(correct), str(other)]


def check_groups(hidden_tk):
    tk, root = hidden_tk
    box = tk.Frame(root); box.pack()
    tools = tk.Frame(box); tools.pack()
    events = []
    scope = dict(vars(N), tk=tk, box=box, table_tools=tools, bg="white", video_mode=True, state={"project": {}})
    names = ["regenerate_selected", "edit_current_selected", "repair_identity_selected", "edit_prompt", "refine_selected",
             "use_scene_image", "remake_clips_selected", "fix_problem_selected", "edit_video_prompt",
              "reslow_selected", "start_pipeline", "open_path", "start_covers_only"]
    for name in names: scope[name] = lambda *a, name=name, **kw: events.append((name, kw))
    node = next(n for n in ast.walk(TREE) if isinstance(n, ast.If) and any(
        isinstance(child, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "action_groups" for t in child.targets)
        for child in n.body))
    exec(compile(ast.Module(body=[node], type_ignores=[]), N.__file__, "exec"), scope)
    root.update_idletasks()
    groups = tools.winfo_children()
    assert [g.cget("text") for g in groups] == ["รูปภาพ", "วิดีโอ"]
    for group in groups:
        buttons = group.winfo_children()
        expected = 7 if group.cget("text") == "วิดีโอ" else 6
        assert len(buttons) == expected
        coords = {(b.grid_info()["row"], b.grid_info()["column"]) for b in buttons}
        desired = {(i // 4, i % 4) for i in range(7)} if expected == 7 else {(r,c) for r in range(2) for c in range(3)}
        assert coords == desired
        assert group.winfo_reqheight() < 130
    cover_button = groups[1].winfo_children()[6]
    assert cover_button.cget("text") == "สร้างหน้าปก"
    assert cover_button.cget("bg").lower() == "#dc2626"
    groups[0].winfo_children()[2].invoke(); groups[1].winfo_children()[1].invoke()
    assert [e[0] for e in events] == ["repair_identity_selected", "fix_problem_selected"]
    button = groups[1].winfo_children()[2]
    # Invoke the registered Tk callback without mapping a window on the desktop.
    command = button.bind("<FocusIn>").split("[", 1)[1].split()[0]
    button.tk.call(command, *(button._w if key == "%W" else "0" for key in button._subst_format))
    assert "ไม่สร้างรูปหรือคลิป" in scope["action_hint"].get()


def test_video_mode_double_click_and_video_prompt_editor_never_queue_images():
    source = Path(N.__file__).read_text(encoding="utf-8")
    assert 'table.bind("<Double-1>", edit_video_prompt if video_mode else edit_prompt)' in source
    editor = next(node for node in ast.walk(TREE) if isinstance(node, ast.FunctionDef)
                  and node.name == "edit_video_prompt")
    calls = {node.func.id for node in ast.walk(editor)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert not {"regenerate_selected", "stage_images", "run_gpt_scenes"} & calls
    notices = []
    callback = load(dict(vars(N), table=SimpleNamespace(selection=lambda: ()),
                         state={"project": None}, page=None,
                         messagebox=SimpleNamespace(showinfo=lambda *a, **kw: notices.append(a))),
                    "edit_video_prompt")
    callback(SimpleNamespace(widget=None))
    assert len(notices) == 1
    assert 'GPT เขียนพรอมต์วิดีโอใหม่ (ดูรูป)' in source
    assert 'บันทึกพรอมต์ภาพแล้วสร้างรูปใหม่' in source


def test_manual_video_prompt_skips_gpt_only_while_request_unchanged(tmp_path):
    image = tmp_path / "frame.png"
    image.write_bytes(b"frame")
    scene = {"image": str(image), "video_prompt": "user direction"}
    scene["manual_video_prompt_key"] = N.operator_visual_review_key(scene)
    logs = []
    scope = dict(vars(N), state={}, log=logs.append,
                 clip_prompt=lambda scene: (_ for _ in ()).throw(RuntimeError("review reached")))
    review = load(scope, "review_clip_prompt")
    review(scene, 113)
    assert logs and "ไม่ส่ง GPT" in logs[0]
    scene["video_prompt"] = "changed"
    with pytest.raises(RuntimeError, match="review reached"):
        review(scene, 113)


def test_sparse_clip_ambience_never_uses_dialogue_shots():
    assert N.clip_ambience_selected({"sound_effects": "เสียงคลื่นทะเล"}, 0)
    assert not N.clip_ambience_selected({"sound_effects": "เสียงคลื่นทะเล"}, 1)
    assert not N.clip_ambience_selected({"dialogue": "สวัสดี", "sound_effects": "เสียงลม"}, 0)
    assert not N.clip_ambience_selected({}, 0)


def check_folding(hidden_tk):
    tk, root = hidden_tk
    box = tk.Frame(root); box.pack()
    settings, run = tk.Frame(box), tk.Frame(box)
    settings.pack(); run.pack()
    value = tk.StringVar(value="selected model")
    tk.Entry(settings, textvariable=value).pack()
    button = tk.Button(run)
    scope = dict(settings_parent=settings, run_row=run, settings_open=[True], settings_button=button)
    toggle = load(scope, "toggle_settings")
    toggle(False); assert settings.winfo_manager() == ""
    toggle(True); assert settings.winfo_manager() == "pack" and value.get() == "selected model"
    assert box.pack_slaves() == [settings, run]


def check_multi_picker(hidden_tk):
    import tempfile
    from tkinter import ttk
    from PIL import Image
    tk, root = hidden_tk
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        scene, a, a2, b = [folder / n for n in ("scene.png", "front.png", "side.png", "other.png")]
        for path in (scene, a, a2, b):
            Image.new("RGB", (30, 40), "blue").save(path)
        project = {"scenes": [{"image": str(scene), "characters": ["Alice", "Bob"]}],
                   "context": {"characters": [{"name": "Alice"}, {"name": "Bob"}]}}
        outputs, errors = [], []
        choices = iter([(str(a), str(a2)), (str(b),)])
        scope = dict(vars(N), tk=tk, ttk=ttk, root=root, page=root, video_mode=True,
            state={"project": project, "busy": False, "folder": str(folder)},
            table=SimpleNamespace(selection=lambda: ("0",)), sync_auto_context=lambda: None,
            attachment_folder=lambda: str(folder), repair_identity=lambda i, record: outputs.append((i, record)),
            filedialog=SimpleNamespace(askopenfilenames=lambda **kw: next(choices)),
            messagebox=SimpleNamespace(showerror=lambda *a, **kw: errors.append(a),
                                       showinfo=lambda *a, **kw: errors.append(a)))
        picker = load(scope, "repair_identity_selected")
        picker()
        win = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        win.withdraw()
        def descendants(w):
            return [c for child in w.winfo_children() for c in [child, *descendants(child)]]
        widgets = descendants(win)
        combo = next(w for w in widgets if isinstance(w, ttk.Combobox))
        buttons = {w.cget("text"): w for w in widgets if isinstance(w, tk.Button)}
        rows = next(w for w in widgets if isinstance(w, tk.Listbox))
        browse = next(v for k,v in buttons.items() if k.startswith("เพิ่มรูปเรฟ"))
        add = next(v for k,v in buttons.items() if k.startswith("เพิ่ม /"))
        submit = next(v for k,v in buttons.items() if k.startswith("แก้ทุกตัวละคร"))
        browse.invoke(); add.invoke()
        assert rows.size() == 1 and "2 รูป" in rows.get(0)
        combo.set("Bob")
        combo.event_generate("<<ComboboxSelected>>")
        root.update()
        browse.invoke(); add.invoke()
        assert rows.size() == 2 and "1 รูป" in rows.get(1)
        submit.invoke()
        assert not errors, errors
        assert len(outputs) == 1 and outputs[0][0] == 0
        targets = outputs[0][1]["targets"]
        assert [(t["character"], t["references"]) for t in targets] == [
            ("Alice", [str(a), str(a2)]), ("Bob", [str(b)])]
        project["scenes"][0]["identity_repair"] = outputs[0][1]
        picker()
        restored = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        restored.withdraw()
        rows2 = next(w for w in descendants(restored) if isinstance(w, tk.Listbox))
        assert rows2.size() == 2
        restored.destroy()


@pytest.mark.parametrize("check", ["groups", "folding", "multi_picker"])
def test_real_tk_controls_in_isolated_process(check):
    # Keep Tcl interpreters/variables out of the API tests' worker threads.
    result = subprocess.run([sys.executable, "-B", __file__, check], capture_output=True,
                            text=True, errors="replace", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    import tkinter as tk
    root = tk.Tk(); root.withdraw()
    try:
        {"groups": check_groups, "folding": check_folding, "multi_picker": check_multi_picker}[sys.argv[1]]((tk, root))
    finally:
        root.destroy()


def test_multi_character_multiple_refs_one_request_and_exact_mapping(tmp_path):
    scope, _ = batch_scope(tmp_path, 1)
    current, a, a2, b = [tmp_path / n for n in ("scene.png", "a.png", "a-side.png", "b.png")]
    for f in (current, a, a2, b):
        f.write_bytes(f.name.encode())
    sent = []
    def generate(prompt, refs, folder, name, aspect, api_context=None):
        sent.append((prompt, refs))
        result = folder / "fixed.png"
        result.write_bytes(b"new output")
        return str(result)
    scope["generate_via_snapgen"] = generate
    make = load(scope, "make_image")
    record = {"targets": [
        {"character": "Alice", "references": [str(a), str(a2)], "context": {"name": "Alice"}, "notes": "hair A"},
        {"character": "Bob", "references": [str(b)], "context": {"name": "Bob"}, "notes": "hair B"},
    ]}
    make("old scene", [str(a), str(a2), str(b)], tmp_path, "multi", "16:9", board=str(current), identity_repair=record)
    assert len(sent) == 1
    prompt, refs = sent[0]
    assert refs == [str(current), str(a), str(a2), str(b)]
    assert "highest priority for Alice: Image 2" in prompt
    assert "Additional identity views for this SAME character: Image 3" in prompt
    assert "highest priority for Bob: Image 4" in prompt
    assert "hair A" in prompt and "hair B" in prompt
    assert "Preserve people not selected" in prompt
    with pytest.raises(N.ImageProviderError):
        make("old scene", [str(a), str(b)], tmp_path, "missing", "16:9", board=str(current), identity_repair=record)
    assert len(sent) == 1
    scope["state"]["project"]["scenes"][0]["identity_repair"] = record
    assert N.identity_repair_refs(record) == [str(a), str(a2), str(b)]
    assert N.identity_repair_refs({"character":"Alice","reference":str(a)}) == [str(a)]
