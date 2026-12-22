"""One-time version upgrade for unchanged, application-owned character presets."""

import hashlib
import json

from ...core.models import LEGACY_VOICE_IDS, Character

# Full normalized configs from earlier releases and the previous clean presets,
# excluding only the database-assigned version. No identity substring or
# role-ID-only matching.
_LEGACY = {
    "whale": {
        "1be94aab9f230939277bb0c46a56219b5915ddeedc05ce745f5a23c5c26db24e",
        "4bc4ed6f9159b82559fd2b69888a2989fb3c6094d1aaebaee17fc75b050a1bcd",
        "58f2eb2af9b7fb8ade8abd9449bd8c691c17fd4d495ca1d5f9b0aca8cc9ceee2",
        "7b69396338e264ddd83118b1deca9eedfa86ca3653386d4d26a44c40a30e3f0d",
        "8533eb01f26d03839652298341407eca8e49308c5171fef9e85c716603315fd2",
        "9b49a0c31bbd5a9ae82acf08a09e63cefb0aae7107b83f4f0a38cbd2f1d122be",
        "c502c1ff0d81547625a819dd59aec9f2073a3610a51c86a4b75ddebd070df598",
        "df52eb5feeab6f9f7405d6ae76915ae0f7f59ff10d500ee1c49eee22668e5097",
        "e9725899336b63ddea4eb1a4998a65cb6c0ddada9326b21dd62f6421ace2f4e1",
        "f25a6c06fce9d128c76ed3d69dd3de5c3d118e83893dcb06f8f0efe8e1b36c52",
        "fcee2e6ac6f43e51e044561b1e6033261f8a299555640bcf54dc86f85f711fb6",
        "3e16a9d1dfa4065b0c5545e0f29857bcedc84460594d8d127b77155364efacfe",
        "70c3f55e82c857052a32f0dcdf6b27292da07dfe5b24dd030fdf048c829b79f0",
        "dc3b07c1580c1cdd14c6eb3d8d92c1e272f0f21218176b5fcf5526933169a1dc",
        "d4b5f856d1f7b7005a61e7b37c2acb3d035787808ccfb38daa3e93902f64e527",
        "c23d93db1d5661ac0e4147ee61d547a2796ecc2e9f01866d3582a4bbffe6984d",
        "ce86f9641554ea4020edbb975db8198976ea2f99e7d7834cd09f8a18dcb9cd64",
        "5616150b5ca4af6e262e45671d79fc8ba1a53bb84596285f62251caf6ae6416a",
        "d5b40e98a197976588e6d50bc89b49b05363ab4669248e20f899cdaf1f46b5f8",
        "fe674a56bd72ad9c833113f1e641dad155f6903f191c260fc0939b189040d4ac",
        "17977df08e4d41bc65d9be6dea2d1ac3d5cb86c11c8e30aee08cb6ab6bd7611a",
        "41205176febfcc15818a6449f57b63fc90f28dde120f5eeebc499457c33bd957",
        "fcc6e7e626716cee12abe9094662c5200603ff587c566d186b41d35ffda1eb1f",
        "0c6a5f4be36f15d1d470c0733595b33d920ee44133f8f2a21036528040385fb1",
        "b725b671193dbba081ce8f067405be098975864024f3c036ca2265c02d0f2625",
        "a2e742a911a16daf7a2d1af92dddb1fa0395299f2867e61c209dfff6ada5b22c",
        "a75e4f4aa3a2cef2776bd522189907c0ac15e1088c2f459ab2fc616707da7cd7",
        "7d18b55dfb290aca906b2de929105a88f0bb7c8fa5ea8269899c187d822c5570",
        "821f4929f1f5ccc6651e56be2ecc41c498980557993a4df2c2b491614bc90e53",
        "96efa29c205fcd1bd53cb4f12a085b83a0dd630ec678feda6e2c75945fc81221",
        "76ab38dcc0c3153895f75ece80688da494f0a7c3a68e7745d584f4b6dcf26bec",
    },
}
_EXPRESSION_PRESET = "bb9d1c07d266fd054f23fef815f71c2a5c21fbad57b9e618ec344e273948f4de"
_STANCE_PRESET = "f80a67dc97733ce5ae8a5015dd68417a01876f2001c66116538a6de96d3bf78b"
_STANCE_LEGACY_SHELL = "802c804bc204144ce51dc46be5004995c9a64538f0d32ef6e66d354141825315"
# The shipped intermediate cards from the previous lineage may all be present
# in an upgraded database. Only the new target adds these migration sources.
_STANCE_PREDECESSORS = {
    "3250850711ab97a91b5a05528258044ceef76b84f451eac8abf5fb558f630f1b",
    "2532d10aad535bd994c6181bde72082045e38c07d8064c550b8705ac30db1d5b",
    "0fdbeb500e5adf5dfec84842abb81991e48f1dfec29f267a8182f2d6bfaa098d",
    "45387c72d03cf88c6f2e5f535078248e723f37663ca074f17b05fe68d84a4877",
    "0285896fcc4c553d74b3afc8890b398e247a904db08625ab2a6efb9864d56806",
    "f3f8c83e1ffa184543e6b76aaa602a9472a444813d5054c4f8f4f1ba5df49cc5",
    "500b1ed009253a7b47c737292b8488c44589d1a46b4b4df9f0ff844d93a1080b",
    "7da79cf2de9a8f068a46eb114b9b678053d1aa34fd428b3675c986e8e46643a4",
}
_REPLACEMENTS = {
    # These released seeds carry the 80/20 whale-girl OC rebalance and short Bilibili comment rhythm.
    "whale": {
        "7da79cf2de9a8f068a46eb114b9b678053d1aa34fd428b3675c986e8e46643a4",
        "2d2f6ab53f56b88f6b58da5411935f6b2390c1756f839b275b1df0791641539c",
        "04b6ec4fe2b29740a402a229bcd0189708e78daa89649c48e4400cdd8f16788d",
        "65c379224149a0be011741de399c871ade1d961b2aeff28496589213b231485e",
        "500b1ed009253a7b47c737292b8488c44589d1a46b4b4df9f0ff844d93a1080b",
        "85103c376d10034d6d77832f0c10384a92cc6f248f0a3fd9fc73e2532114e162",
        "f3f8c83e1ffa184543e6b76aaa602a9472a444813d5054c4f8f4f1ba5df49cc5",
        "65be1aafc30655f601b2afde0ba25e6aef85c73ef6ab25dacdca6f85eef0c3cb",
        "0285896fcc4c553d74b3afc8890b398e247a904db08625ab2a6efb9864d56806",
        "cd30803fa567069a3f8d2fdcc765927508b0cdfbf4f2b7df49c6149d72e29618",
        "45387c72d03cf88c6f2e5f535078248e723f37663ca074f17b05fe68d84a4877",
        "96efa29c205fcd1bd53cb4f12a085b83a0dd630ec678feda6e2c75945fc81221",
        "0fdbeb500e5adf5dfec84842abb81991e48f1dfec29f267a8182f2d6bfaa098d",
        "76ab38dcc0c3153895f75ece80688da494f0a7c3a68e7745d584f4b6dcf26bec",
        "2532d10aad535bd994c6181bde72082045e38c07d8064c550b8705ac30db1d5b",
        "29ed1ea17d584c1791733ee655a285d11646895316637fcd8d852fb65553a5ae",
        "699be53c2b517f6cbe6802b731f1c2bc5d811b6c503da76d12be52798df097f1",
        _EXPRESSION_PRESET,
        _STANCE_PRESET,
        _STANCE_LEGACY_SHELL,
    },
}
# Fresh installations receive the full seed. Existing versions gain only the original upgrade fields.
_CONTENT_FIELDS = ("core", "style", "rules", "lore", "sources", "license_status")


def _fingerprint(config):
    try:
        data = Character.model_validate(config).model_dump()
    except (ValueError, TypeError):
        # Unknown fields and malformed historical/custom configs are left alone.
        return None
    data.pop("version", None)
    data.pop("aliases", None)
    data.pop("display_name", None)
    # Compare using the spelling in the original fingerprints, even after an equivalent voice rename.
    for old, current in LEGACY_VOICE_IDS.items():
        if data["voice_profile"] == current:
            data["voice_profile"] = old
            break
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _matches_previous_preset(card, known, *, expression_upgrade):
    if _fingerprint(card) in known:
        return True
    if not expression_upgrade:
        return False
    # Binding a platform account doesn't customize the voice. Match only the exact
    # preceding release after validating and separating these operator-owned fields.
    candidate = {k: v for k, v in card.items() if k != "_edit_identity"}
    if _fingerprint(candidate) is None:
        return False
    for key in ("bilibili_owner", "owner_address"):
        candidate.pop(key, None)
    return _fingerprint(candidate) == _STANCE_PRESET


def upgrade_bundled_characters(store, seeds):
    """Append a normal version; never rewrite history, drafts or authorizations.

    Every stored version must be a known old preset. A custom historical version
    protects the role even if its active version was reverted to an old default.
    The new version itself then makes this upgrade idempotent and respects later
    explicit rollbacks. Operator-edited seed files are not migration targets.
    """
    for seed in seeds:
        character_id = seed["id"]
        known = _LEGACY.get(character_id)
        target_fingerprint = _fingerprint(seed)
        if not known or target_fingerprint not in _REPLACEMENTS[character_id]:
            continue
        expression_upgrade = target_fingerprint == _EXPRESSION_PRESET
        if character_id == "whale" and target_fingerprint in {_STANCE_PRESET, _STANCE_LEGACY_SHELL, _EXPRESSION_PRESET}:
            known = known | _STANCE_PREDECESSORS
        # Protect the read/check/save sequence from concurrent startup workers;
        # save_character remains the owner of normal version assignment/activation.
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            if store.one(
                "SELECT 1 FROM characters c JOIN character_archives a "
                "ON a.character_id=c.id AND a.version=c.active_version WHERE c.id=?",
                (character_id,),
            ):
                continue
            try:
                history = store.versions(character_id, include_archived=True)
            except (ValueError, TypeError):
                continue
            if not history or not all(
                _matches_previous_preset(item, known, expression_upgrade=expression_upgrade) for item in history
            ):
                continue
            active = store.character(character_id)
            if not _matches_previous_preset(active, known, expression_upgrade=expression_upgrade):
                continue
            target = Character.model_validate(seed).model_dump()
            updated = active | {field: target[field] for field in _CONTENT_FIELDS}
            if expression_upgrade and active.get("speaking_style"):
                updated["speaking_style"] = target["speaking_style"]
            if target_fingerprint in {_STANCE_PRESET, _EXPRESSION_PRESET} and active.get("self_description"):
                updated["self_description"] = target["self_description"]
            if target_fingerprint in {_STANCE_PRESET, _EXPRESSION_PRESET} and active.get("aliases") == ["大肥鱼", "小鲸鱼"]:
                updated["aliases"] = target["aliases"]
            store.save_character(updated)
