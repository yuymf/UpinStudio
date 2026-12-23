#!/usr/bin/env python3
"""
taxonomy.py — 受控词表：景别 / 类别 / 运镜 / 节奏 / 转场

移植自 reelbench-skills（Apache-2.0）
  上游：https://github.com/eternityspring/reelbench-skills
  文件：skills/video-shots/scripts/video-shots.mjs  +  references/taxonomy.md
  commit：0d2743ade386195caeb6d156da2810cdf6e35a03
  上游版权：见同目录 LICENSE / NOTICE
本地改动：JS → Python；去掉报告渲染相关的颜色/深度字段（本仓不出 HTML 报告），
          判据原文压缩进 docstring；新增 `kind` 常量与统一的 `is_valid()`。

为什么要有这张表：拉片表的价值在于**可汇总**。每人一套说法的表统计不出任何东西，
所以写不在表里的词，入库当场拒绝（DB 层还有 trigger 兜底，见 schema/003）。
判不准时按判据选**最保守**的那个，把不确定写进 note —— 猜一个确定的词比写一个
模糊的词更糟：前者会被下游当成事实。
"""
from __future__ import annotations

# ---------------------------------------------------------------- 词表种类
KIND_SHOT_SCALE = "shot_scale"
KIND_CATEGORY = "category"
KIND_CAMERA = "camera"
KIND_RHYTHM = "rhythm"
KIND_TRANSITION = "transition"
# 内容方向（一级）：博主/选题属于哪条赛道 —— 用户「二级分类」诉求的一级
KIND_SUBJECT_CLASS = "subject_class"
# 内容方向（二级）：挂在 subject_class 之下，meta.parent 写死父级
KIND_SUBJECT_SUBCLASS = "subject_subclass"
# 素材类型：这条素材是「视频片段」还是「剧照 / 经典镜头 / 口播文稿 / 音乐」
KIND_MEDIA_TYPE = "media_type"
# ---- v2 语义字段（卡 t_88ea86de，依据情报 261021-镜头语义体系与检索方案.md §3.1 第二档）
# 这三个是**受控枚举**，图和 mood 自由文本的区别就在这：可汇总、可筛、有 DB trigger 兜底。
KIND_MOOD_PRIMARY = "mood_primary"
KIND_PLACE = "place"
KIND_ACTION = "action"
# usability 只有 5 个值，但它是「代码 + 模型」共同裁决的字段：代码算 sharpness /
# 边缘密度 / 边框能量给出硬证据，模型只补代码答不了的 text-heavy。最终值落在
# shots.usability 列上（schema/007），tags 里只留模型原始提议供审计。
KIND_USABILITY = "usability"

KINDS = (KIND_SHOT_SCALE, KIND_CATEGORY, KIND_CAMERA, KIND_RHYTHM, KIND_TRANSITION,
         KIND_SUBJECT_CLASS, KIND_SUBJECT_SUBCLASS, KIND_MEDIA_TYPE,
         KIND_MOOD_PRIMARY, KIND_PLACE, KIND_ACTION, KIND_USABILITY)

# ---------------------------------------------------------------- 景别（8 值）
# 按**人物在画框里占多大**判，不按焦段判；画面没人就按同等距离的物体换算。
SHOT_SIZES = {
    "none": {"zh": "无景别", "en": "n/a",
             "note": "黑场、纯字卡、纯图形——画框里没有被取景的空间。字卡和黑场一律用它"},
    "extreme-wide": {"zh": "大远景", "en": "extreme wide",
                     "note": "人小于画高 1/4，或根本找不到人：山川、城市、全景航拍"},
    "wide": {"zh": "全景", "en": "wide",
             "note": "人占画高 1/3 到全身带环境，脚在画内"},
    "medium-wide": {"zh": "中远景", "en": "medium wide",
                    "note": "膝盖以上到全身，环境仍占大半"},
    "medium": {"zh": "中景", "en": "medium", "note": "腰以上，环境还看得清"},
    "medium-close": {"zh": "中近景", "en": "medium close",
                     "note": "胸以上，背景开始虚化——对话戏的默认景别"},
    "close": {"zh": "特写", "en": "close-up", "note": "肩以上，脸占画面大半；物体特写同级"},
    "extreme-close": {"zh": "大特写", "en": "extreme close-up",
                      "note": "五官局部、手指、物件细节，画面里只剩一件东西"},
}

# ---------------------------------------------------------------- 类别（11 值）
# 景别回答「拍得多近」，类别回答「为什么要有这一镜」。一镜只能选一个类别；
# 同时在干两件事时，选**剪辑师删掉它会最先心疼的那件**。
# evidence：该类别必须拿出的证据字段，门会查（与上游一致）。
SHOT_CATEGORIES = {
    "establishing": {"zh": "定场", "en": "establishing", "evidence": None,
                     "note": "交代这是哪儿、有谁、什么时间。换景第一镜通常是它"},
    "subject": {"zh": "主体", "en": "subject", "evidence": None,
                "note": "跟着人或物体走的常规叙事镜头"},
    "dialogue": {"zh": "对话", "en": "dialogue", "evidence": "audio",
                 "note": "有人在说话，正反打的任意一边"},
    "reaction": {"zh": "反应", "en": "reaction", "evidence": "subjects",
                 "note": "不说话，只有听、看、愣住——短剧里最便宜的戏"},
    "insert": {"zh": "插入特写", "en": "insert", "evidence": None,
               "note": "一个动作或细节被单独拎出来当重音"},
    "pov": {"zh": "主观", "en": "POV", "evidence": None,
            "note": "画面就是某个人眼睛看到的东西"},
    "empty": {"zh": "空镜", "en": "empty", "evidence": "no-subjects",
              "note": "画面里没有人，只有环境、天气、物件"},
    "product": {"zh": "产品展示", "en": "product", "evidence": None,
                "note": "商品/界面被当作主角展示"},
    "text-card": {"zh": "字卡", "en": "text card", "evidence": "onscreenText",
                  "note": "画面主体就是文字：标题、字幕卡、片尾版权"},
    "transition": {"zh": "转场镜头", "en": "transition", "evidence": None,
                   "note": "这一镜本身是过渡：黑场、白闪、专门用来接的空景"},
    "archive": {"zh": "引用素材", "en": "archive", "evidence": None,
                "note": "屏摄、新闻画面、别人的片段、闪回的旧素材"},
}

# ---------------------------------------------------------------- 运镜（22 值）
# `motion` 是这个运镜在像素上**必然**留下的痕迹，运镜门只查这一条：
#   still   固定机位——只要没有大主体运动，帧间差就该接近 0
#   subtle  轻微/局部变化——不设门，实测值给人看
#   strong  整幅画面必然移动——实测接近 0 就一定是判错了
# 判据第一条：**先问整幅画面动了吗？** 画面不动、只有人在动，就是 static。
CAMERA_MOVES = {
    "static": {"zh": "固定", "en": "static", "motion": "still",
               "note": "机位不动。人在画面里跑也照样是固定"},
    "push-in": {"zh": "推", "en": "push in", "motion": "strong",
                "note": "机身整体靠近被摄体，背景透视跟着变"},
    "pull-out": {"zh": "拉", "en": "pull out", "motion": "strong",
                 "note": "机身整体后退"},
    "zoom-in": {"zh": "变焦推", "en": "zoom in", "motion": "strong",
                "note": "焦段变化，透视不变——和推拉的区别就在背景会不会涌过来"},
    "zoom-out": {"zh": "变焦拉", "en": "zoom out", "motion": "strong",
                 "note": "焦段变化，透视不变"},
    "pan-left": {"zh": "左摇", "en": "pan left", "motion": "strong",
                 "note": "机位不动，机身水平转"},
    "pan-right": {"zh": "右摇", "en": "pan right", "motion": "strong",
                  "note": "机位不动，机身水平转"},
    "tilt-up": {"zh": "上摇", "en": "tilt up", "motion": "strong",
                "note": "机位不动，机身垂直转"},
    "tilt-down": {"zh": "下摇", "en": "tilt down", "motion": "strong",
                  "note": "机位不动，机身垂直转"},
    "truck-left": {"zh": "左移", "en": "truck left", "motion": "strong",
                   "note": "机身水平平移"},
    "truck-right": {"zh": "右移", "en": "truck right", "motion": "strong",
                    "note": "机身水平平移"},
    "pedestal-up": {"zh": "升", "en": "pedestal up", "motion": "strong",
                    "note": "机身垂直升降"},
    "pedestal-down": {"zh": "降", "en": "pedestal down", "motion": "strong",
                      "note": "机身垂直升降"},
    "tracking": {"zh": "跟拍", "en": "tracking", "motion": "strong",
                 "note": "跟着运动的主体走，主体在画框里位置基本不变"},
    "arc": {"zh": "环绕", "en": "arc", "motion": "strong", "note": "绕着主体转圈"},
    "whip-pan": {"zh": "甩镜", "en": "whip pan", "motion": "strong",
                 "note": "快到拉出模糊的摇，通常兼作转场"},
    "handheld": {"zh": "手持微晃", "en": "handheld", "motion": "subtle",
                 "note": "构图不变，画面持续小幅呼吸——纪实感的主要来源"},
    "shake": {"zh": "剧烈晃动", "en": "shake", "motion": "strong",
              "note": "大幅度抖动：爆炸、奔跑、假装摄影机被撞"},
    "rack-focus": {"zh": "变焦点", "en": "rack focus", "motion": "subtle",
                   "note": "机位构图都不变，焦点在前后景之间转移"},
    "micro-push": {"zh": "微推", "en": "micro push", "motion": "subtle",
                   "note": "极慢的推，几秒内只走一点点——情绪镜头常用"},
    "roll": {"zh": "旋转", "en": "roll", "motion": "strong", "note": "画面绕光轴转"},
    "drone": {"zh": "航拍移动", "en": "drone", "motion": "strong",
              "note": "空中机位的整体位移"},
}

# ---------------------------------------------------------------- 节奏（8 值）
# 前几张表回答「怎么拍的」，这张回答「观众为什么还没划走」。
# 判不准就留空（整片留空允许，半张表不行——门会拦）。
RHYTHM_ROLES = {
    "hook": {"zh": "钩子", "en": "hook",
             "note": "反常、冲突、或直接给结果——「这什么情况？」开篇 3–5 秒"},
    "setup": {"zh": "铺垫", "en": "setup", "note": "看懂后面所必需的信息：谁、在哪、要干什么"},
    "build": {"zh": "递进", "en": "build", "note": "压力/信息在累加，比上一镜更进一步"},
    "beat": {"zh": "重音", "en": "beat", "note": "一个动作或细节被单独拎出来砸实"},
    "turn": {"zh": "转折", "en": "turn", "note": "事情朝反方向走了，全片一两处"},
    "payoff": {"zh": "兑现", "en": "payoff", "note": "前面埋的东西给出结果：爽点、笑点、泪点"},
    "breath": {"zh": "换气", "en": "breath", "note": "留白：空镜、停顿、环境音"},
    "close": {"zh": "收口", "en": "close", "note": "落点：结论、金句、字卡、引导"},
}

# ---------------------------------------------------------------- 转场（8 值）
# 省略等于 cut。上游有此表，本仓保留以便将来记录入点方式（当前入库管线不写）。
TRANSITIONS = {
    "cut": {"zh": "硬切", "en": "cut", "note": "一帧之内换画面，绝大多数镜头都是它"},
    "dissolve": {"zh": "叠化", "en": "dissolve", "note": "两画面重叠几帧到几十帧，检测器最容易漏刀"},
    "fade-in": {"zh": "淡入", "en": "fade in", "note": "从黑（或白）淡出画面"},
    "fade-out": {"zh": "淡出", "en": "fade out", "note": "画面淡到黑（或白）"},
    "whip": {"zh": "甩切", "en": "whip", "note": "靠一次甩镜的模糊接上"},
    "match-cut": {"zh": "匹配剪辑", "en": "match cut", "note": "前后两镜的形状或动作对齐了才切"},
    "wipe": {"zh": "划像", "en": "wipe", "note": "一条边推过画面"},
    "morph": {"zh": "特效转场", "en": "morph", "note": "变形、粒子、模板动效"},
}

# ---------------------------------------------------------------- 内容方向（一级，13 值）
# 回答「这条素材属于哪条赛道」，供用户按赛道找素材（出行/科技/生活/AI/游戏/影视/搞笑/
# 知识/美食/运动/音乐/动漫/军事历史）。
# 粒度是**选题赛道**而不是画面元素：一条《LPL 战队盘点》是「游戏」，
# 不因为画面里有键盘就变成「科技」。二级见 SUBJECT_SUBCLASS。
#
# 2026-10-21 补漏（卡 t_5b187fdb）：用户点名「体育、音乐、动漫、军事历史」四条，前一条已
# 有 `sports` 覆盖，后三条缺一级，各补一个值。补的原则与「电竞归游戏」一致：**用户点名的
# 是一条赛道，同一条赛道内部再分二级**，不因为叫法不同就另开一级（见 sports 的 note）。
SUBJECT_CLASSES = {
    "travel": {"zh": "出行", "en": "travel",
               "note": "旅行、路况、自驾、公共交通、目的地实拍；旅途中的见闻也算"},
    "tech": {"zh": "科技", "en": "tech",
             "note": "数码评测、硬件开箱、发布会、极客实验、软件工具；不含纯 AI 话题"},
    "life": {"zh": "生活", "en": "life",
             "note": "日常生活、vlog、居家、穿搭、情感、杂谈；没有明确赛道归属的通用生活流"},
    "ai": {"zh": "AI", "en": "AI",
           "note": "大模型、AI 工具、提示词、Agent、机器学习相关的选题"},
    "game": {"zh": "游戏", "en": "game",
             "note": "游戏实况、游戏新闻、电竞赛事、攻略、玩家文化；含电竞（电竞归游戏，不另开一级）"},
    "film": {"zh": "影视", "en": "film",
             "note": "电影、剧集、综艺、影评、拉片；也含历史电影与经典片段引用。"
                     "动画/漫画归 anime，真人影视归这里"},
    "comedy": {"zh": "搞笑", "en": "comedy",
               "note": "搞笑剪辑、鬼畜、段子、整活、节目效果；内容形式是笑点而非题材"},
    "knowledge": {"zh": "知识", "en": "knowledge",
                  "note": "科普、讲解、考据、观点、时事评述；信息密度是主要价值"},
    "food": {"zh": "美食", "en": "food",
             "note": "做饭、探店、吃播、食材、厨具"},
    "sports": {"zh": "运动", "en": "sports",
               "note": "健身、球类、户外运动、极限运动，以及**体育赛事资讯**（NBA/足球/冬奥等）；"
                       "电竞归 game，归游戏是因为它的内容形态（实况/赛事/选手故事）与游戏同构"},
    "music": {"zh": "音乐", "en": "music",
              "note": "音乐现场、演奏翻唱、乐评歌曲解析、乐理科普；只把音乐当题材，不按画面元素判"},
    "anime": {"zh": "动漫", "en": "anime",
              "note": "番剧、新番、漫画、动漫评述与名场面；与 film 的分界：film 收真人影视，"
                      "动漫收动画/漫画内容"},
    "military-history": {"zh": "军事历史", "en": "military history",
                         "note": "战史讲解、武器装备、军情分析；与 knowledge 的分界：knowledge 讲"
                                 "原理与观点，这里讲军事与历史本身"},
}

# ---------------------------------------------------------------- 内容方向（二级）
# 二级必须挂在一级之下：meta.parent 写父级值，DB trigger 会校验
# 「assets.subject_subclass 的父级 == assets.subject_class」，挂错当场拒。
SUBJECT_SUBCLASSES = {
    # —— 游戏
    "esports": {"zh": "电竞赛事", "en": "esports", "parent": "game",
                "note": "LPL/LCK/瓦/CS 等职业联赛、战队盘点、选手故事"},
    "game-news": {"zh": "游戏新闻", "en": "game news", "parent": "game",
                  "note": "版本更新、发行/停服、业界八卦、财报"},
    "gameplay": {"zh": "游戏实况", "en": "gameplay", "parent": "game",
                 "note": "实机画面、攻略演示、彩蛋、BUG 展示"},
    "game-culture": {"zh": "玩家文化", "en": "game culture", "parent": "game",
                     "note": "梗、二创、玩家关系、社区生态"},
    # —— 科技
    "hardware": {"zh": "数码硬件", "en": "hardware", "parent": "tech",
                 "note": "手机/PC/相机/外设的评测与开箱"},
    "software": {"zh": "软件工具", "en": "software", "parent": "tech",
                 "note": "App、操作系统、效率工具、折腾实录"},
    "space-tech": {"zh": "前沿科技", "en": "frontier tech", "parent": "tech",
                   "note": "航天、芯片、新能源等硬核科技产业"},
    # —— AI
    "ai-tool": {"zh": "AI 工具", "en": "ai tool", "parent": "ai",
                "note": "具体模型/产品的用法、评测、教程"},
    "ai-news": {"zh": "AI 资讯", "en": "ai news", "parent": "ai",
                "note": "行业动态、论文、公司与政策"},
    "ai-practice": {"zh": "AI 实践", "en": "ai practice", "parent": "ai",
                    "note": "用 AI 做具体事（剪辑/写作/自动化）的实录与复盘"},
    # —— 出行
    "road-trip": {"zh": "自驾路途", "en": "road trip", "parent": "travel",
                  "note": "自驾、沿途、公路、加油站"},
    "city-walk": {"zh": "城市漫步", "en": "city walk", "parent": "travel",
                  "note": "城市街区、city walk、老城"},
    "transport": {"zh": "交通工具", "en": "transport", "parent": "travel",
                  "note": "飞机/高铁/地铁/汽车本身的体验与测评"},
    # —— 影视
    "film-review": {"zh": "影评拉片", "en": "film review", "parent": "film",
                    "note": "讲电影、拆解镜头、导演创作谈"},
    "classic-clip": {"zh": "经典片段", "en": "classic clip", "parent": "film",
                     "note": "历史电影、经典桥段的引用与再解析"},
    # —— 生活
    "vlog": {"zh": "日常 vlog", "en": "vlog", "parent": "life",
             "note": "一天怎么过、日常记录"},
    "emotion": {"zh": "情感话题", "en": "emotion", "parent": "life",
                "note": "人际关系、情绪、观点表达"},
    # —— 知识
    "explainer": {"zh": "科普讲解", "en": "explainer", "parent": "knowledge",
                  "note": "把一件事讲清楚"},
    "commentary": {"zh": "观点评述", "en": "commentary", "parent": "knowledge",
                   "note": "对事件/现象的评论"},
    # —— 搞笑
    "variety": {"zh": "综艺整活", "en": "variety", "parent": "comedy",
                "note": "综艺名场面、整活企划"},
    "meme": {"zh": "梗与鬼畜", "en": "meme", "parent": "comedy",
             "note": "网络梗、二创、魔改"},
    # —— 美食
    "cooking": {"zh": "烹饪制作", "en": "cooking", "parent": "food",
                "note": "做菜、烘焙、食材处理"},
    "food-review": {"zh": "探店吃播", "en": "food review", "parent": "food",
                    "note": "去吃、评测、探店"},
    # —— 运动
    "fitness": {"zh": "健身训练", "en": "fitness", "parent": "sports",
                "note": "力量、增肌、减脂、训练计划"},
    "outdoor-sport": {"zh": "户外运动", "en": "outdoor sport", "parent": "sports",
                      "note": "徒步、骑行、攀岩、滑雪等"},
    # 用户点名「体育」而库里只有「运动」时补的二级：赛事资讯（战报/转会后/球队故事）
    # 与「运动本身」分开，避免一条《NBA 总决赛集锦》和一条《卧推教学》被混成一类
    "sports-news": {"zh": "体育资讯", "en": "sports news", "parent": "sports",
                    "note": "赛事战报、转会后动态、球队/选手故事、奥运等大赛报道"},
    "sports-event": {"zh": "体育赛事", "en": "sports event", "parent": "sports",
                     "note": "职业联赛/杯赛/奥运/世锦赛的完整赛程与对阵"},
    # —— 音乐（一级 music，2026-10-21 补，chief 方案 4 项）
    "music-live": {"zh": "现场演出", "en": "live", "parent": "music",
                   "note": "演唱会、音乐节、Livehouse、路演、舞台实况"},
    "instrument": {"zh": "乐器演奏", "en": "instrument", "parent": "music",
                   "note": "独奏、合奏、Cover、改编、指弹、即兴"},
    "music-review": {"zh": "乐评盘点", "en": "review", "parent": "music",
                     "note": "乐评、歌曲解析、乐理科普、音乐史"},
    "music-video": {"zh": "MV", "en": "music video", "parent": "music",
                    "note": "官方 MV、歌词动画、同人 MV"},
    # —— 动漫（一级 anime，2026-10-21 补，chief 方案 4 项）
    "anime-clip": {"zh": "动画切片", "en": "clip", "parent": "anime",
                   "note": "高燃/催泪/名场面 cut、AMV/MAD 二创"},
    "anime-review": {"zh": "漫评解说", "en": "review", "parent": "anime",
                     "note": "漫评、剧情解析、角色考据、原作讨论"},
    "anime-production": {"zh": "制作幕后", "en": "production", "parent": "anime",
                         "note": "分镜、作画、声优、制作笔记、原画集"},
    "cosplay": {"zh": "COS与展台", "en": "cosplay", "parent": "anime",
                "note": "角色扮演、展会实拍、手办开箱、COSER 访谈"},
    # —— 军事历史（一级 military-history，2026-10-21 补，chief 方案 4 项）
    "mil-history": {"zh": "战史讲解", "en": "mil history", "parent": "military-history",
                    "note": "战役经过、战争进程、史料考据"},
    "modern-military": {"zh": "现代装备", "en": "modern military", "parent": "military-history",
                        "note": "现役坦克/战机/舰船/导弹的构造与性能"},
    "archive-footage": {"zh": "档案素材", "en": "archive footage", "parent": "military-history",
                        "note": "年代久远的军事影像、战地实拍、阅兵录像"},
    "re-enact": {"zh": "还原重现", "en": "re enact", "parent": "military-history",
                 "note": "兵棋推演、战役复盘、装备实地还原"},
}

# ---------------------------------------------------------------- 素材类型（6 值）
# 「这条素材以什么形式存在」。口播文稿不是画面，所以额外要求转写文本（DB 门禁）。
MEDIA_TYPES = {
    "video_clip": {"zh": "视频片段", "en": "video clip",
                   "note": "从视频里切出来的镜头片段（当前库内 99% 是这种）"},
    "film_still": {"zh": "影视剧照", "en": "film still",
                   "note": "电影/剧集的静帧截图、剧照、海报"},
    "classic_shot": {"zh": "经典镜头", "en": "classic shot",
                     "note": "历史电影或有代表性的经典镜头（可带出处）"},
    "oral_script": {"zh": "口播文稿", "en": "oral script",
                    "note": "口播/念稿类文本素材；必须带 transcript_text，否则没有意义"},
    "music": {"zh": "音乐素材", "en": "music",
              "note": "BGM、音效、纯音乐片段"},
    "other": {"zh": "其他", "en": "other", "note": "以上都不是时的兜底"},
}

# ---------------------------------------------------------------- 主情绪（12 值，v2）
# 为什么要有它：`mood` 是自由文本，筛不出来。「情绪明亮的空镜」这类查询需要的是**可枚举**
# 的主情绪轴。粒度刻意粗：12 档是「LLM 判得准」和「剪辑师用得上」的交集（参考 MovieNet
# 的 place/action 词表——它 90/80 类是按影视工业分的，我们按粗语义分）。
# valence/arousal 两个连续值单独给，不在枚举里硬凑。
MOOD_PRIMARY = {
    "calm": {"zh": "平静", "en": "calm", "valence": 0.5, "arousal": 0.2,
             "note": "无事发生的空镜、稳定环境镜头"},
    "bright": {"zh": "明亮", "en": "bright", "valence": 0.8, "arousal": 0.5,
               "note": "高调光、白/浅色画面、白天晴天"},
    "warm": {"zh": "温暖", "en": "warm", "valence": 0.7, "arousal": 0.3,
             "note": "暖色温、居家感、人情味"},
    "cheerful": {"zh": "欢快", "en": "cheerful", "valence": 0.9, "arousal": 0.7,
                 "note": "笑、玩耍、庆祝、明亮快节奏"},
    "romantic": {"zh": "浪漫", "en": "romantic", "valence": 0.7, "arousal": 0.4,
                 "note": "暧昧、亲密、柔光、双人"},
    "lonely": {"zh": "孤独", "en": "lonely", "valence": 0.2, "arousal": 0.1,
               "note": "单人、空旷、冷色调、背影"},
    "tense": {"zh": "紧张", "en": "tense", "valence": 0.2, "arousal": 0.8,
              "note": "对峙、倒计时、快切、压迫构图"},
    "oppressive": {"zh": "压抑", "en": "oppressive", "valence": 0.1, "arousal": 0.5,
                   "note": "阴暗、低饱和、封闭空间、沉重"},
    "cold": {"zh": "冷峻", "en": "cold", "valence": 0.3, "arousal": 0.4,
             "note": "金属、蓝灰、科技感、无情绪人脸"},
    "absurd": {"zh": "荒诞", "en": "absurd", "valence": 0.4, "arousal": 0.6,
               "note": "反差、拼贴、不合逻辑的并列"},
    "hot-blooded": {"zh": "热血", "en": "hot blooded", "valence": 0.8, "arousal": 0.95,
                    "note": "竞技、爆发、燃、快切高潮"},
    "sad": {"zh": "悲伤", "en": "sad", "valence": 0.1, "arousal": 0.3,
            "note": "哭、离别、暗调、静态沉重"},
    # v3 补的两个非情绪值：v2 的 12 个值全是「情绪」，导致空镜/字卡/图表被强行
    # 归到 calm 或 bright（实测 calm 占 65%，筛「平静」筛出整库）。情绪字段必须
    # 允许回答「这段画面没有情绪，它在提供信息」。
    "neutral-screen": {"zh": "中性空镜", "en": "neutral screen", "valence": 0.5, "arousal": 0.1,
                       "note": "黑场、纯色底、无叙事内容的过场/空镜；画面本身不带情绪"},
    "informative": {"zh": "信息展示", "en": "informative", "valence": 0.5, "arousal": 0.3,
                    "note": "图表、数据可视化、屏幕录制、讲解界面；目的是传信息不是传情绪"},
}

# ---------------------------------------------------------------- 场景（16 值，v2）
# 「场景」族= 腾讯云媒体智能标签清单里的人物/场景/物体/事件的「场景」。刻意粗：
# LLM 判「地铁站台」这种具体地标不可靠，判「交通工具」很稳。
PLACES = {
    "indoor": {"zh": "室内", "en": "indoor", "note": "屋子里的通用空间（分不出是哪间）"},
    "street": {"zh": "街景", "en": "street", "note": "道路、人行道、城中户外通行空间"},
    "nature": {"zh": "自然", "en": "nature", "note": "树、草、土地为主，非荒野"},
    "sky": {"zh": "天空", "en": "sky", "note": "天空为主体（含空镜、日出日落、云）"},
    "vehicle": {"zh": "交通工具", "en": "vehicle",
                "note": "车内/车厢/机舱内外，含车窗外"},
    "office": {"zh": "办公室", "en": "office", "note": "工位、会议室、工位隔间"},
    "restaurant": {"zh": "餐厅", "en": "restaurant", "note": "饭店、食堂、咖啡馆、吧台"},
    "shop": {"zh": "商店", "en": "shop", "note": "货架、柜台、商场、超市"},
    "kitchen": {"zh": "厨房", "en": "kitchen", "note": "灶台、水槽、案板、备餐"},
    "bedroom": {"zh": "卧室", "en": "bedroom", "note": "床、床头、私人睡眠空间"},
    "sports-outdoor": {"zh": "户外运动", "en": "sports outdoor",
                       "note": "球场、跑道、山道、健身房外"},
    "stage": {"zh": "舞台", "en": "stage", "note": "舞台、演出场地、灯光架"},
    "factory": {"zh": "工厂", "en": "factory", "note": "产线、车间、机械、仓库"},
    "water": {"zh": "水面", "en": "water", "note": "海、湖、河、泳池，水面为画面主体"},
    "mountain": {"zh": "山野", "en": "mountain", "note": "山、林、荒野，视野开阔"},
    "other": {"zh": "其他", "en": "other", "note": "以上都不像时的兜底"},
}

# ---------------------------------------------------------------- 动作（15 值，v2）
# 「事件」族。同样刻意粗：14 个高频人体动作，不含细分手势。
# `none` 是实测补的第 15 个值（偏离情报 §3.1 的「14 值」）：
# 火兰朋克这类素材里字卡/空镜/物体特写占相当比例，画面里**没有人在动**。
# 不给 `none`，模型被 schema 逼着从 14 个动作里挑一个 —— 实测 20 镜里有 8 镜的
# 字卡被打成 `standing`（画面里一个人都没有）。这是 schema 缺陷，不是模型缺陷：
# 枚举不给「无」这个合法答案，标注结果就一定是编的。
ACTIONS = {
    "none": {"zh": "无人物动作", "en": "none",
             "note": "画面里没有人（空镜/字卡/物体特写），或人静止到看不出动作"},
    "walking": {"zh": "走", "en": "walking", "note": "在画面里位移，步速正常"},
    "running": {"zh": "跑", "en": "running", "note": "快速位移，含追逐"},
    "sitting": {"zh": "坐", "en": "sitting", "note": "坐着，可带手上动作"},
    "standing": {"zh": "站", "en": "standing", "note": "站着不动"},
    "eating": {"zh": "吃", "en": "eating", "note": "进食、饮水"},
    "making": {"zh": "做手工", "en": "making", "note": "手作、维修、写字、操作工具"},
    "driving": {"zh": "开车", "en": "driving", "note": "驾驶，含手握方向盘/车把"},
    "cycling": {"zh": "骑行", "en": "cycling", "note": "自行车、摩托、马"},
    "talking": {"zh": "说话", "en": "talking", "note": "口型在动、对镜/对镜头讲话"},
    "listening": {"zh": "倾听", "en": "listening", "note": "听人说话，无口型"},
    "laughing": {"zh": "笑", "en": "laughing", "note": "明显笑容、笑到动作变形"},
    "crying": {"zh": "哭", "en": "crying", "note": "流泪、哭泣表情"},
    "sleeping": {"zh": "睡觉", "en": "sleeping", "note": "闭眼躺/趴，静止"},
    "applauding": {"zh": "拍手", "en": "applauding", "note": "鼓掌、挥手、招呼"},
}

# ---------------------------------------------------------------- 可用性（9 值，v3）
# 剪辑师真正问的一句话是「这镜头能不能用」。v2 的 5 值把两类完全不同的废片塞进同一个
# `text-heavy`（实测 87% 的镜头塌进 clean、65% 塌进 calm，等于没分类）。v3 按
# 「为什么不能用」拆开，让筛选时能直接排除一类而不是一刀切：
#   文字/图形占画面 → text-card（整屏字卡，不可用）／usable-overlay（大字但主体还看得清，可叠字）
#   构图/画幅受限   → wide-only（只能在全景别裁）／insert-only（只能当插入镜头，当主镜太弱）
#   曝光           → overexposed（高光溢出，皮肤/天空死白）
# 代码仍保留否决权：模糊/贴边/杂乱是像素级硬证据，模型说什么都不改。
USABILITY = {
    "clean": {"zh": "干净可用", "en": "clean",
              "note": "主体清楚、无大面积糊、无文字墙、构图没把主体切断"},
    "cluttered": {"zh": "杂乱", "en": "cluttered",
                  "note": "边缘密度高：背景碎、信息多，主体不突出"},
    "text-card": {"zh": "字卡/纯图形", "en": "text card",
                  "note": "整屏字幕卡、标题板、纯色/纯图形卡；几乎没有实拍画面可用"},
    "usable-overlay": {"zh": "大字但可叠字", "en": "usable overlay",
                       "note": "画面里有明显文字/UI，但主体仍可辨，适合当叠字底或快切过场"},
    "insert-only": {"zh": "仅宜插入", "en": "insert only",
                    "note": "画面成立但信息量弱（物体特写、过渡镜），只适合当插入镜头"},
    "wide-only": {"zh": "仅宜全景", "en": "wide only",
                  "note": "主体小、留白多或分辨率不足，裁切后必糊，只能用整幅全景"},
    "blurry": {"zh": "模糊", "en": "blurry",
               "note": "拉普拉斯方差低于阈值：糊、噪点、或运动拖影"},
    "cropped": {"zh": "切断", "en": "cropped",
                "note": "主体被画框边缘切断，边框能量异常高"},
    "overexposed": {"zh": "过曝", "en": "overexposed",
                    "note": "高光溢出、死白成片，皮肤或天空丢层次"},
}

# ---------------------------------------------------------------- 索引
VOCAB = {
    KIND_SHOT_SCALE: SHOT_SIZES,
    KIND_CATEGORY: SHOT_CATEGORIES,
    KIND_CAMERA: CAMERA_MOVES,
    KIND_RHYTHM: RHYTHM_ROLES,
    KIND_TRANSITION: TRANSITIONS,
    KIND_SUBJECT_CLASS: SUBJECT_CLASSES,
    KIND_SUBJECT_SUBCLASS: SUBJECT_SUBCLASSES,
    KIND_MEDIA_TYPE: MEDIA_TYPES,
    KIND_MOOD_PRIMARY: MOOD_PRIMARY,
    KIND_PLACE: PLACES,
    KIND_ACTION: ACTIONS,
    KIND_USABILITY: USABILITY,
}

# v2 新增的四族枚举（含在 shots.tags 里受 trigger 校验的键 → kind 映射）。
# `shots_validate_tags()` 的 ARRAY 要和它保持一致，否则新键写库时没有库层兜底。
TAG_KEY_KINDS = (
    ("shot_scale", KIND_SHOT_SCALE),
    ("category", KIND_CATEGORY),
    ("camera", KIND_CAMERA),
    ("rhythm", KIND_RHYTHM),
    ("transition_in", KIND_TRANSITION),
    ("subject_class", KIND_SUBJECT_CLASS),
    ("subject_subclass", KIND_SUBJECT_SUBCLASS),
    ("media_type", KIND_MEDIA_TYPE),
    ("mood_primary", KIND_MOOD_PRIMARY),
    ("place", KIND_PLACE),
    ("action", KIND_ACTION),
    ("usability", KIND_USABILITY),
)

# ---------------------------------------------------------------- 空话词表
# 画面描述/节奏理由要能拿去核对。「氛围感很强」既不能验证也不能复现。
VAGUE_WORDS = (
    "氛围感", "高级感", "视觉冲击", "令人", "唯美", "美不胜收", "大气磅礴",
    "震撼人心", "画面感十足", "很美", "非常美", "精美绝伦", "赏心悦目", "引人入胜",
)
VAGUE_WORDS_EN = (
    "atmospheric", "atmosphere is", "cinematic vibe", "visually stunning",
    "visually striking", "breathtaking", "gorgeous", "mesmerizing",
    "captivating", "evocative", "aesthetically", "beautifully shot", "stunning",
    "epic feel", "moody vibe",
)
# 画面描述的废话开头：镜头表里每行都在写镜头，不用再声明一遍。
FILLER_OPENERS = ("这个镜头", "这一镜头", "本镜", "该镜头", "此镜头")
FILLER_OPENERS_EN = ("this shot", "the shot", "in this shot", "this scene",
                     "in this scene", "we see", "the camera shows",
                     "the image shows", "the frame shows", "here we")


def is_valid(kind: str, value: str | None) -> bool:
    """value 是否在该 kind 的词表里。None/空串视为「未标」，不算非法。"""
    if value is None or value == "":
        return True
    table = VOCAB.get(kind)
    if table is None:
        raise KeyError(f"未知词表 kind={kind!r}（有 {', '.join(KINDS)}）")
    return value in table


def values_of(kind: str) -> list[str]:
    return list(VOCAB[kind].keys())


def zh_of(kind: str, value: str) -> str:
    entry = VOCAB.get(kind, {}).get(value)
    return entry["zh"] if entry else value


def motion_class_of(camera: str) -> str | None:
    """运镜 → 像素痕迹档（still / subtle / strong）。未知运镜返回 None。"""
    entry = CAMERA_MOVES.get(camera)
    return entry["motion"] if entry else None


def camera_prompt_choices() -> str:
    """给 LLM 用的紧凑选项串：`static=固定, push-in=推, ...`"""
    return ", ".join(f"{k}={v['zh']}" for k, v in CAMERA_MOVES.items())


def scale_prompt_choices() -> str:
    return ", ".join(f"{k}={v['zh']}" for k, v in SHOT_SIZES.items())


def rhythm_prompt_choices() -> str:
    return ", ".join(f"{k}={v['zh']}" for k, v in RHYTHM_ROLES.items())


def subject_prompt_choices() -> str:
    """给 LLM 用的紧凑选项串：`game=游戏, esports=电竞赛事, ...`（含二级）。"""
    out = ", ".join(f"{k}={v['zh']}" for k, v in SUBJECT_CLASSES.items())
    return out


def subclass_prompt_choices(parent: str | None = None) -> str:
    """给 LLM 用的二级选项串。给了 parent 就只列该一级下的二级。"""
    table = SUBJECT_SUBCLASSES
    if parent:
        table = {k: v for k, v in table.items() if v.get("parent") == parent}
    return ", ".join(f"{k}={v['zh']}" for k, v in table.items())


def parent_of(subclass: str) -> str | None:
    """二级 → 一级。未知值返回 None。"""
    entry = SUBJECT_SUBCLASSES.get(subclass or "")
    return entry.get("parent") if entry else None


def subclasses_of(subject_class: str) -> list[str]:
    """一级 → 它下面的全部二级值。"""
    return [k for k, v in SUBJECT_SUBCLASSES.items() if v.get("parent") == subject_class]


def media_prompt_choices() -> str:
    return ", ".join(f"{k}={v['zh']}" for k, v in MEDIA_TYPES.items())
