# 角色卡、音色与形象

角色、音色和素材是独立引用；评论与直播共用接口，更换OC不改调度器或Provider。角色由[角色规范](../specs/foundation/runtime-and-characters.md)维护，关系及记忆见[记忆规范](../specs/foundation/memory.md)。

工作室默认提供大肥鱼角色卡。新建角色由系统分配稳定 ID，人设、说话风格和台词示例从空白开始，音色和形象使用项目默认绑定。

1. 在「角色工作室 → 角色卡」通过「新建角色卡」填写角色名称。列表按首次创建时间排列，最早创建的在最上方。内部 ID 可在「高级 JSON 源码」查看。
2. 在「编辑角色卡」设置前台显示名、人设名称、常用称呼、身份和口吻。前台显示名用在对话、通话和直播，留空时显示角色 ID。模型使用人设名称和常用称呼。多个称呼用逗号分隔。选中卡片后可激活，有未保存修改可直接「保存并激活」。
3. 大肥鱼预设沿用 `whale_reference`。新建空白卡使用默认形象，部署已登记且备有瑶瑶参考录音时选用 `yaoyao_reference`，其余环境选用内置 `neutral_reference`。可在卡片内更换音色。参考音色通过 Omni 生成新句，固定样本播放登记的原句。[声音清单与许可](../../config/voices.json)
4. 图片放assets/sea_salt/，建立manifest.json，再将avatar_manifest指向assets/sea_salt/manifest.json。复制时可暂复用旧清单，换原创素材后独立替换。

最小清单示意：

    {
      "entries": [
        {"id":"idle","tag":"idle","path":"assets/sea_salt/idle.png","source":"原创","license_status":"owned","character_id":"sea_salt"},
        {"id":"talk","tag":"talking","path":"assets/sea_salt/talk.gif","source":"原创","license_status":"owned","character_id":"sea_salt"}
      ]
    }

常用标签为 `idle`、`talking`、`cheerful`、`angry`、`confused`、`shy` 和 `gift`，缺图时回退待机。为 WAV 音效填写对应文本，Mock 事件通过 `metadata.asset_id` 引用已登记素材。歌曲在直播曲库中维护。

角色音色和素材清单分别登记。更换参考后用相同台词和一条新句试听，检查原文和声线。激活角色或编辑当前角色会停止旧待播队列，已有草稿和回执继续保留来源。编辑当前角色后，重新启用对应的自主运营权限。

## 角色输入

在「角色工作室 → 角色卡 → 核心人设与性格」编辑「角色自述（常驻）」和「说话风格（常驻）」。自述用角色自己的话写明身份，风格写平常怎样开口。两项各限单行 120 字，对应高级 JSON 顶层的 `self_description` 和 `speaking_style`。住房、饮食喜好、往事和示例对白可以写在完整设定中。

前台 Omni 和后台 Agent 使用同一张完整角色卡。简短自述和口吻留空时，系统可从旧卡的 `core.identity` 或 `style.instructions` 提取开头的完整短句作为补充。原有性格、背景、示例和 Lore 仍随完整卡片提供，读取不会改写旧卡。`core.blacklist` 中的词汇不再注入常驻系统提示词，仅保留用于离线评测与负样本诊断。

选中角色卡后，在左侧列表下方的「B 站号主」填写 UID 或个人空间链接，点击「查询账号」预览头像、昵称和 UID，点击昵称可打开个人空间。也可以选「使用当前登录账号」。点击「保存角色」完成绑定，左侧角色卡列表会显示号主昵称。清空此项并保存可解除绑定。观众问「你是谁家的鱼」时，角色可按自己的口吻介绍所绑定的号主。

直播、评论、私信和动态读取当前选中的角色卡。模型由配置的推理服务提供，切换服务不改变角色卡。角色预设文件的历史由 Git 管理。 [角色输入规范](../specs/foundation/runtime-and-characters.md#角色生成方式)

## 形象与衣橱

在「角色工作室 → 角色卡 → 编辑角色卡 → 形象与衣橱」页内标签中管理当前角色的形态与衣橱造型：

1. **切换当前形态与穿搭：** 可在「Q版形态（`q`）」与「成女形态（`mature`）」之间切换，并选择当前生效的服装造型；仅切换形态且当前服装不支持目标形态时，系统会自动切到兼容造型。该切换只更新运行时具身状态，不会改写角色卡版本，也不会使已开启的自主运营授权失效。
2. **管理衣橱造型与参考图：** 可新增自定义造型（填写名称、适用形态范围 `q` / `mature` / `both`、外观描述及生图指引），编辑或删除自定义造型（内置默认造型不可删除；删除当前穿戴造型时自动回退到同形态默认造型）。每套造型可单独上传或清除 PNG/JPEG 参考图（≤ 4 MiB），未上传时自动回退使用角色默认形态参考图；生图与照镜子工具统一读取当前选中造型及其参考图。
3. **私聊常驻视觉锚定：** 可在同页开启或关闭「私聊常驻视觉锚定」（默认开启，可随时关闭）。开启后，会在私聊 Base 上下文中附带当前造型的 224px 缩略图帮助视觉对齐，并通过多模态 SSE 逐字流式回复；日常话题不强制提及外貌，且不会注入到公开评论渠道。

## 初始大肥鱼内容与替换

默认六种 GIF 统一使用 [YunYueSama 的大肥鱼 Q 版图集](https://github.com/YunYueSama/codex-deepseek-pet)：蓝紫渐层长发、圆脸蓝眼、鲸鳍、单条鲸尾、深蓝女仆装和白色鲸鱼围裙。完整角色帧经裁出、缩放和 GIF 编码，待机、招呼、开心、生气、困惑、礼物保持同一套造型。招呼动画用于说话状态，不表示口型同步。作者署名和完整素材条款见 [素材来源](../../third_party/whale-avatar/UPSTREAM.md)，逐项来源与动作帧在 assets/whale/manifest.json；声音引用独立维护。可用 `uv run --with pillow python tools/import_whale_avatar.py` 重建图片，原图留在忽略的 tmp/。

唱歌的`sing_open`／`sing_closed`复用同一图集的现成张嘴／闭嘴帧；新OC可在自身manifest提供同名标签，缺失则回退待机。两张图按人声活动数据切换开合。仅重建这两帧可加`--singing-only`。

大肥鱼的参考音频和固定试听均取自 [sirmn6 的 GPT-SoVITS 发布包](https://www.modelscope.cn/datasets/sirmn6/da-fei-yu-gpt-sovits)。其中 `ref/dafeiyu_ref.wav` 用作 Omni 参考，`samples/sample1.wav` 是合成试听。训练数据来自[尹紫鹭幻想社（Bilibili）](https://www.modelscope.cn/datasets/YinZilu/da-fei-yu-girl-voice-zh)，音频采用 [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)。瑶瑶等其他音色各自的来源、署名与条款见[音色配置](../../config/voices.json)。

音色在配置中分别记录来源和适用场景。更换声音时同步更新资料，并用目标场景试听。
