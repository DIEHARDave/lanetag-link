from lanetag_link import moonconf as mc


MAIN = """[server]
host: 0.0.0.0

[authorization]
trusted_clients:
    10.0.0.0/8
    127.0.0.0/8  # loopback
cors_domains:
    *.lan
    http://app.fluidd.xyz

[include mod_data/*.moonraker.conf]
"""


def test_get_list_reads_multiline_and_comments():
    assert mc.get_list(MAIN, "trusted_clients") == ["10.0.0.0/8", "127.0.0.0/8"]
    assert mc.get_list(MAIN, "cors_domains") == ["*.lan", "http://app.fluidd.xyz"]
    assert mc.get_list(MAIN, "missing") is None


def test_add_to_existing_list_keeps_layout():
    out = mc.add_to_list(MAIN, "cors_domains", ["https://projects.die-hard.net"])
    assert "    http://app.fluidd.xyz\n    https://projects.die-hard.net\n" in out
    assert "127.0.0.0/8  # loopback" in out
    assert mc.get_list(out, "cors_domains")[-1] == "https://projects.die-hard.net"


def test_add_is_idempotent():
    once = mc.add_to_list(MAIN, "cors_domains", ["https://x.example"])
    assert mc.add_to_list(once, "cors_domains", ["https://x.example"]) == once


def test_inline_value_gets_continuation():
    text = "[authorization]\ncors_domains: http://a.example\n"
    out = mc.add_to_list(text, "cors_domains", ["http://b.example"])
    assert mc.get_list(out, "cors_domains") == ["http://a.example", "http://b.example"]


def test_new_section_carries_base_list():
    out = mc.add_to_list("[server]\nhost: 0.0.0.0\n", "trusted_clients", ["192.168.1.50"], base=["192.168.0.0/16"])
    assert mc.get_list(out, "trusted_clients") == ["192.168.0.0/16", "192.168.1.50"]


def files_zmod(user_text=""):
    return {
        "moonraker.conf": MAIN,
        "mod_data/user.moonraker.conf": user_text,
    }


def test_effective_follows_include_order():
    files = files_zmod("[authorization]\ncors_domains:\n  https://only.example\n")
    vals, setter, order = mc.effective("moonraker.conf", files.get, mc.glob_from_list(list(files)), "cors_domains")
    assert vals == ["https://only.example"]
    assert setter == "mod_data/user.moonraker.conf"
    assert order == ["moonraker.conf", "mod_data/user.moonraker.conf"]


def test_include_before_section_loses():
    main = "[include extra.conf]\n\n[authorization]\ncors_domains:\n  http://main.example\n"
    files = {"moonraker.conf": main, "extra.conf": "[authorization]\ncors_domains:\n  http://extra.example\n"}
    vals, setter, _ = mc.effective("moonraker.conf", files.get, mc.glob_from_list(list(files)), "cors_domains")
    assert vals == ["http://main.example"] and setter == "moonraker.conf"


def test_plan_prefers_user_file_and_copies_list():
    plan = mc.plan_auth("moonraker.conf", files_zmod("# my stuff\n"), {"cors_domains": ["https://projects.die-hard.net"]})
    assert plan.file == "mod_data/user.moonraker.conf"
    assert plan.after["cors_domains"] == ["*.lan", "http://app.fluidd.xyz", "https://projects.die-hard.net"]
    assert plan.new_text.startswith("# my stuff")


def test_plan_nothing_to_do():
    plan = mc.plan_auth("moonraker.conf", files_zmod(), {"trusted_clients": ["10.0.0.0/8"]})
    assert plan.file is None


def test_plan_skips_file_read_too_early():
    main = "[include user.moonraker.conf]\n\n[authorization]\ncors_domains:\n  http://main.example\n"
    files = {"moonraker.conf": main, "user.moonraker.conf": ""}
    plan = mc.plan_auth("moonraker.conf", files, {"cors_domains": ["https://new.example"]})
    assert plan.file == "moonraker.conf"
    assert plan.after["cors_domains"] == ["http://main.example", "https://new.example"]


def test_plan_new_file_in_wildcard_folder():
    main = "[authorization]\ncors_domains:\n  http://fw.example\n\n[include extended/moonraker/*.cfg]\n"
    files = {"moonraker.conf": main, "extended/moonraker/10_fw.cfg": "[server]\n"}
    plan = mc.plan_auth("moonraker.conf", files, {"cors_domains": ["https://new.example"]})
    assert plan.file == "extended/moonraker/92_lanetag_link.cfg"
    assert plan.is_new_file
    assert plan.after["cors_domains"] == ["http://fw.example", "https://new.example"]
    assert "Delete this file to undo" in plan.new_text


def kiln_listing(main_text):
    return [
        mc.ListedFile("moonraker.conf", [], None, None),
        mc.ListedFile("/usr/share/fw/updates.conf", ["update_manager"], None, None),
        mc.ListedFile("/data/cfg/moonraker.conf", ["server", "authorization"], "moonraker.conf", main_text),
        mc.ListedFile("/data/plugins/x.conf", ["update_manager x"], None, None),
    ]


def test_listed_plan_edits_the_setter():
    text = "[server]\n\n[authorization]\ncors_domains:\n  http://a.example\n"
    plan = mc.plan_auth_listed(kiln_listing(text), {"cors_domains": ["http://a.example"]},
                               {"cors_domains": ["https://b.example"]})
    assert plan.file == "moonraker.conf"
    assert mc.get_list(plan.new_text, "cors_domains") == ["http://a.example", "https://b.example"]


def test_listed_plan_refuses_a_file_that_is_overridden():
    text = "[server]\n\n[authorization]\ncors_domains:\n  http://old.example\n"
    try:
        mc.plan_auth_listed(kiln_listing(text), {"cors_domains": ["http://real.example"]},
                            {"cors_domains": ["https://b.example"]})
    except mc.PlanError:
        return
    raise AssertionError("should refuse")


def test_listed_plan_refuses_unreadable_auth_file():
    listing = kiln_listing("[server]\n")
    listing[3] = mc.ListedFile("/data/plugins/x.conf", ["authorization"], None, None)
    try:
        mc.plan_auth_listed(listing, {"cors_domains": []}, {"cors_domains": ["https://b.example"]})
    except mc.PlanError as e:
        assert "use SSH" in str(e)
        return
    raise AssertionError("should refuse")


def test_listed_plan_restart_only_when_file_already_has_it():
    text = "[server]\n\n[authorization]\ncors_domains:\n  http://a.example\n  https://b.example\n"
    plan = mc.plan_auth_listed(kiln_listing(text), {"cors_domains": ["http://a.example"]},
                               {"cors_domains": ["https://b.example"]})
    assert plan.file is None


def test_plan_restart_only_when_files_already_have_it():
    files = {"moonraker.conf": "[authorization]\ncors_domains:\n  https://b.example\n"}
    # Moonraker still runs the old list, but the files already hold the new one.
    plan = mc.plan_auth("moonraker.conf", files, {"cors_domains": ["https://b.example"]})
    assert plan.file is None
