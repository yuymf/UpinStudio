-- ============================================================================
-- 023_cinematic_techniques.sql — 技法字典（卡 t_23ac7311）
--
-- 这张表回答一个问题：库里的枚举值（`shot_scale` / `camera` / `mood_primary`…）
-- **翻译成 prompt 该怎么说**。它是 `panel/prompt_template.py` 拼 prompt 的唯一词源：
-- 模板里不许出现硬编码的技法措辞，全部 `code → prompt_fragment` 查这张表。
--
-- 为什么不一张大表灌几百条
-- ------------------------
-- 字典的价值在于**每个可枚举值都有且只有一条**，而不是条目多。库里能实际出现的
-- 值只有三类来源：VLM 受控词表（vendor/reelbench/taxonomy.py）、几何分类器
-- camera_geo 的 12 个输出、以及 mood_primary 的 14 档。种子就按这三处的并集灌，
-- 多一条少一条都会在 tests/test_cinematic_techniques_t_23ac7311.py 的
-- 「枚举 ⊆ 字典」断言上炸掉。
--
-- 命名红线（与 f_camera / f_shot_scale 对齐）
-- -------------------------------------------
-- `kind='shot_scale'` / `kind='camera'` 的 `code` **必须**逐字等于
-- `shots.tags.shot_scale` / `shots.tags.camera` 的取值（含 `none` / `static` 这类
-- 看起来像"没标"的值）。不许另立一套命名：分面筛选用的是 tags 里的值，
-- 字典一旦改名，从"按运镜找镜头"到"技法→prompt"这条路就断了。
-- mood 同理，逐字等于 `mood_primary` 的 14 个枚举值（实测口径，见 021 的
-- `f_mood_primary`）。lighting / editing 库里没有对应列，是本表自有词表。
--
-- 内容来源与法律边界
-- ------------------
-- 只借鉴**技法名与分类**（用于确认命名口径），`prompt_fragment` 全部本文自写，
-- 不复制第三方 prompt 正文。`source_ref` 记可核对的出处：库内词表指到源码，
-- 外部索引指到中性整理标记（如 `upinstudio:curated:2026-10`，不是网页搬运）。
--
-- 幂等：建表 IF NOT EXISTS；种子 ON CONFLICT (kind, code) DO UPDATE ——
--   让本文件始终是片段的唯一正本（改文案改这里，重跑即生效）。
-- 依赖：无（独立字典表）
-- 回滚：schema/rollback/999_rollback_023.sql
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS cinematic_techniques (
    -- shot_scale / camera / lighting / mood / editing：同一 code 在不同域下允许重名，
    -- 所以主键是 (kind, code) 而不是 code。
    kind               text NOT NULL
                       CHECK (kind IN ('shot_scale', 'camera', 'lighting', 'mood', 'editing')),
    code               text NOT NULL CHECK (code ~ '^[a-z0-9][a-z0-9-]*$'),
    name_zh            text NOT NULL,
    name_en            text NOT NULL,
    -- prompt 里直接拼进去的英文技法片段（本文自写，一句话只说这一件事）
    prompt_fragment    text NOT NULL,
    -- 同一片段的中文可读版：给用户看懂"这句英文在说什么"，也便于审阅
    prompt_fragment_zh text,
    source_ref         text,
    note               text,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, code)
);

COMMENT ON TABLE cinematic_techniques IS
    '技法字典：枚举值 → prompt 片段。kind=shot_scale/camera 的 code 逐字对齐 shots.tags 取值。';

-- 按域取全量（模板加载器一次性拉全表按 kind 分桶）。
CREATE INDEX IF NOT EXISTS idx_cinematic_techniques_kind
    ON cinematic_techniques (kind, code);

-- ---------------------------------------------------------------------------
-- 景别（9 值：taxonomy.SHOT_SIZES 的全部取值，含 none）
-- ---------------------------------------------------------------------------
INSERT INTO cinematic_techniques (kind, code, name_zh, name_en, prompt_fragment, prompt_fragment_zh, source_ref, note) VALUES
('shot_scale', 'none', '无景别', 'n/a',
 'No framed space: treat the frame as a flat graphic field, text card or black frame, with no readable subject depth.',
 '画框里没有被取景的空间（黑场/字卡/纯图形），按平面图形处理，不做空间纵深。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', '字卡与黑场专用；不要和 extreme-wide 混用'),
('shot_scale', 'extreme-wide', '大远景', 'extreme wide',
 'Extreme wide shot: subject smaller than a quarter of the frame height, environment and geography dominate, horizon readable.',
 '大远景：人小于画高 1/4，环境与地形主导，地平线可辨。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'wide', '全景', 'wide',
 'Wide shot: full body inside the frame with feet visible, environment still holds most of the composition.',
 '全景：全身带环境，脚在画内，环境仍占大半画面。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'medium-wide', '中远景', 'medium wide',
 'Medium wide shot: framing from the knees up, subject and environment share the frame.',
 '中远景：膝盖以上，人与环境各占一半。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'medium', '中景', 'medium',
 'Medium shot: frame the subject from the waist up, background still legible, the workhorse framing for dialogue.',
 '中景：腰以上，环境还看得清，对话戏的默认景别。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'medium-close', '中近景', 'medium close',
 'Medium close shot: frame from the chest up, background begins to fall out of focus.',
 '中近景：胸以上，背景开始虚化。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'close', '特写', 'close-up',
 'Close-up: head and shoulders fill most of the frame, background reduced to soft shapes.',
 '特写：肩以上，脸占画面大半，背景退成软形状。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),
('shot_scale', 'extreme-close', '大特写', 'extreme close-up',
 'Extreme close-up: one facial feature, hand or object detail fills the frame; no environment left.',
 '大特写：五官局部/手/物件细节占满画面，不留环境。',
 'vendor/reelbench/taxonomy.py#SHOT_SIZES', NULL),

-- ---------------------------------------------------------------------------
-- 运镜（22 值：taxonomy.CAMERA_MOVES 的全部取值，覆盖 camera_geo 的 12 个输出
--        与 VLM 历史写入的 16 个值）
-- ---------------------------------------------------------------------------
('camera', 'static', '固定', 'static',
 'Locked-off camera on a fixed support: no pan, no tilt, no zoom, framing identical from first to last frame.',
 '机位固定：不摇不移不变焦，首尾构图完全一致。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '人在画面里跑也算 static'),
('camera', 'push-in', '推', 'push in',
 'Push in: the camera body physically moves toward the subject, background perspective expands with visible parallax.',
 '推：机身实际靠近被摄体，背景透视扩张并带视差。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'pull-out', '拉', 'pull out',
 'Pull out: the camera body retreats from the subject, foreground foreground elements slide past the lens.',
 '拉：机身后退，前景元素从镜头旁掠过。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'zoom-in', '变焦推', 'zoom in',
 'Zoom in: focal length increases while the camera stays put, perspective unchanged, no parallax.',
 '变焦推：焦段变长而机位不动，透视不变、无视差。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '与 push-in 的区别就在背影会不会涌过来'),
('camera', 'zoom-out', '变焦拉', 'zoom out',
 'Zoom out: focal length decreases while the camera stays put, the frame widens without parallax.',
 '变焦拉：焦段变短而机位不动，画面变宽但无视差。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'pan-left', '左摇', 'pan left',
 'Pan left: rotate the camera horizontally from right to left on a fixed point, new space enters from the left edge.',
 '左摇：机位固定，机身从右向左水平转，新空间从左边进画。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'pan-right', '右摇', 'pan right',
 'Pan right: rotate the camera horizontally from left to right on a fixed point, new space enters from the right edge.',
 '右摇：机位固定，机身从左向右水平转，新空间从右边进画。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'tilt-up', '上摇', 'tilt up',
 'Tilt up: rotate the camera vertically upward on a fixed point, the horizon drops out of the bottom of the frame.',
 '上摇：机位固定，机身向上转，地平线从画面下方沉出。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'tilt-down', '下摇', 'tilt down',
 'Tilt down: rotate the camera vertically downward on a fixed point, the horizon rises through the frame.',
 '下摇：机位固定，机身向下转，地平线从画面上移。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'truck-left', '左移', 'truck left',
 'Truck left: the camera body slides horizontally to the left, foreground and background shift at different rates.',
 '左移：机身水平左移，前后景位移速度不同（有视差）。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '无深度图时 2D 光流分不开摇与移，字典只负责措辞'),
('camera', 'truck-right', '右移', 'truck right',
 'Truck right: the camera body slides horizontally to the right, parallax separates foreground from background.',
 '右移：机身水平右移，视差把前后景分开。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'pedestal-up', '升', 'pedestal up',
 'Pedestal up: the whole camera rises vertically, keeping the lens axis level.',
 '升：机身整体垂直上升，光轴保持水平。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'pedestal-down', '降', 'pedestal down',
 'Pedestal down: the whole camera descends vertically, keeping the lens axis level.',
 '降：机身整体垂直下降，光轴保持水平。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'tracking', '跟拍', 'tracking',
 'Tracking shot: the camera travels with the moving subject, the subject holds roughly the same spot in frame while the background streams past.',
 '跟拍：机位随主体移动，主体在画框里位置基本不变，背景流动。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '需要主体语义，几何分类器不猜'),
('camera', 'arc', '环绕', 'arc',
 'Arc shot: the camera orbits around the subject at a constant radius, the background sweeps behind it.',
 '环绕：以恒定半径绕主体转，背景在主体后面扫过。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'whip-pan', '甩镜', 'whip pan',
 'Whip pan: snap the camera horizontally at high speed, strong directional blur mid-move, land on a second readable subject.',
 '甩镜：高速水平甩动，中途强烈方向性模糊，末端落到第二个可读主体。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '常兼作转场'),
('camera', 'handheld', '手持微晃', 'handheld',
 'Handheld camera: holding the framing while a small organic sway and breathing motion runs through the whole take.',
 '手持：构图不变，全程带着小幅呼吸式晃动。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '纪实感的主要来源'),
('camera', 'shake', '剧烈晃动', 'shake',
 'Aggressive camera shake: large irregular jolts with motion blur on the peaks, reads as impact or running.',
 '剧烈晃动：大幅度不规则抖动，峰值带运动模糊，读作撞击或奔跑。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'rack-focus', '变焦点', 'rack focus',
 'Rack focus: camera position and framing stay fixed, focus transfers between foreground and background.',
 '变焦点：机位与构图不动，焦点在前后景之间转移。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'micro-push', '微推', 'micro push',
 'Micro push: an extremely slow creep toward the subject, only a few percent of frame over several seconds.',
 '微推：极慢地靠近主体，几秒内只走画面百分之几。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', '情绪镜头常用'),
('camera', 'roll', '旋转', 'roll',
 'Roll: rotate the camera around the lens axis, the horizon tilts steadily in one direction.',
 '旋转：机身绕光轴转，地平线持续朝同一方向倾斜。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),
('camera', 'drone', '航拍移动', 'drone',
 'Drone move: an airborne camera translating smoothly over the scene at altitude, ground geometry sweeping underneath.',
 '航拍：空中机位平顺位移，地面几何在下方扫过。',
 'vendor/reelbench/taxonomy.py#CAMERA_MOVES', NULL),

-- ---------------------------------------------------------------------------
-- 光线（本表自有词表；库里没有对应列，由 prompt 模板从 color_tone/brightness 推断）
-- ---------------------------------------------------------------------------
('lighting', 'high-key', '高调光', 'high-key',
 'High-key lighting: bright even fill, minimal shadow, low contrast, surfaces clean and open.',
 '高调光：明亮均匀的补光，阴影极少，低反差。',
 'upinstudio:curated:2026-10 (category=Lighting)', '只借鉴技法名'),
('lighting', 'low-key', '低调光', 'low-key',
 'Low-key lighting: large areas of shadow, one motivated key light, high contrast with crushed blacks.',
 '低调光：大面积阴影，单一动机光，高反差、黑位压低。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'golden-hour', '黄金时刻', 'golden hour',
 'Golden hour light: low warm sun, long soft shadows, amber highlights and gentle falloff.',
 '黄金时刻：低位暖阳，长而柔的影子，琥珀色高光。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'blue-hour', '蓝调时刻', 'blue hour',
 'Blue hour light: cool ambient twilight, deep blue shadows, no direct sun, quiet low-contrast mood.',
 '蓝调时刻：冷调暮光，蓝色阴影，无直射阳光。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'soft-diffused', '柔光', 'soft diffused',
 'Soft diffused light: broad source, gradual shadow transitions, flattering and texture-preserving.',
 '柔光：大面积光源，阴影过渡平缓，保留质感。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'hard-shadow', '硬光', 'hard light',
 'Hard light: small or distant source, crisp shadow edges, strong texture and abrupt light-to-dark transitions.',
 '硬光：小面积或远距离光源，阴影边缘锐利，明暗突变。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'silhouette-backlight', '逆光剪影', 'silhouette backlight',
 'Silhouette backlight: bright background, subject rendered as a dark readable shape, features deliberately hidden.',
 '逆光剪影：背景明亮，主体成为可读的暗形状，五官刻意隐去。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
('lighting', 'neon-practical', '实用霓虹', 'neon practical',
 'Practical neon lighting: visible in-scene sources, coloured glow spilling on faces and wet surfaces, mixed colour temperature.',
 '实用霓虹：画面内的可见光源，彩色溢光落在人与湿润表面，色温混杂。',
 'upinstudio:curated:2026-10 (category=Lighting)', NULL),
-- 下面两条是**色温**而不是"时刻"：库里只有 color_tone 文本，没有时间信息，
-- 自动推断只能说到"暖主光/冷环境光"，不许直接断言 golden hour / blue hour
-- （那是"什么时候拍的"，脚本看不见，断言就是编）。
('lighting', 'warm-key', '暖主光', 'warm key',
 'Warm key light: amber-leaning key on the subject, gentle warm falloff into the background.',
 '暖主光：偏琥珀的主光落在主体上，向背景温和衰减。',
 'vendor/reelbench/taxonomy.py（color_tone 词表：暖色调/暖黄）', '只按色温说，不断言拍摄时刻'),
('lighting', 'cool-ambient', '冷环境光', 'cool ambient',
 'Cool ambient light: blue-leaning ambient fill, low colour temperature contrast, calm unlit shadows.',
 '冷环境光：偏蓝的环境补光，低色温反差，阴影安静。',
 'vendor/reelbench/taxonomy.py（color_tone 词表：冷色调/冷白/蓝白）', '只按色温说，不断言拍摄时刻'),

-- ---------------------------------------------------------------------------
-- 情绪（14 值：逐字对齐库里 mood_primary 的受控枚举）
-- ---------------------------------------------------------------------------
('mood', 'calm', '平静', 'calm',
 'Calm: unhurried pace, stable framing, nothing competes for attention.',
 '平静：节奏不急，构图稳定，没有抢注意力的元素。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'neutral-screen', '屏录中性', 'neutral screen',
 'Neutral screen-capture feel: flat even lighting, no dramatic grading, interface legible above style.',
 '屏录中性：平淡均匀的光，不做戏剧化调色，界面可读优先于风格。',
 'shots.tags.mood_primary（实测枚举）', '屏幕/界面素材的默认档'),
('mood', 'informative', '说明性', 'informative',
 'Informative: composition serves clarity, subject centred and steady, supporting detail visible.',
 '说明性：构图为讲清楚服务，主体居中稳定，细节可见。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'warm', '温暖', 'warm',
 'Warm: amber-leaning palette, soft light, comfortable and inviting spacing.',
 '温暖：偏琥珀的色调，光柔和，空间舒展。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'cheerful', '欢快', 'cheerful',
 'Cheerful: bright key, lifted saturation, energetic but weightless motion.',
 '欢快：明亮主光，饱和抬高，动作轻快。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'tense', '紧张', 'tense',
 'Tense: tight or off-balance framing, suppressed motion, pressure built by what is left out of frame.',
 '紧张：构图偏紧或失衡，动作收敛，压力来自画外。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'bright', '明快', 'bright',
 'Bright: high exposure with clean whites, open space, minimal shadow mass.',
 '明快：曝光偏高、白位干净，空间开阔，阴影少。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'lonely', '孤独', 'lonely',
 'Lonely: a single small subject inside a large empty field, negative space carrying the feeling.',
 '孤独：大留白里的小主体，情绪由负空间承担。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'absurd', '荒诞', 'absurd',
 'Absurd: a deadpan straight-on composition with one deliberately illogical element left unexplained.',
 '荒诞：正面对着拍、表情平直，画面里留一个不合逻辑的元素不作解释。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'cold', '冷峻', 'cold',
 'Cold: blue-leaning palette, desaturated midtones, hard edges and restrained motion.',
 '冷峻：偏蓝色调，中间调去饱和，边缘硬、动作克制。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'oppressive', '压抑', 'oppressive',
 'Oppressive: heavy low ceiling or crowding frame, dim fill, subject visually pressed by the space.',
 '压抑：低矮或拥挤的画框，补光很弱，主体被空间压住。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'romantic', '浪漫', 'romantic',
 'Romantic: soft light and shallow depth, warm skin tones, gentle drifting motion.',
 '浪漫：柔光浅景深，肤色偏暖，动作轻缓。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'hot-blooded', '热血', 'hot-blooded',
 'Hot-blooded: saturated warm palette, dynamic low angles, forward-driving motion.',
 '热血：高饱和暖调，低角度，向前推进的运动。',
 'shots.tags.mood_primary（实测枚举）', NULL),
('mood', 'sad', '悲伤', 'sad',
 'Sad: muted palette, downward gaze or lowered framing, motion that slows and settles.',
 '悲伤：低饱和，视线向下或机位偏低，动作放慢收住。',
 'shots.tags.mood_primary（实测枚举）', NULL),

-- ---------------------------------------------------------------------------
-- 剪辑（本表自有词表；库里没有对应列，供人工按技法查措辞）
-- ---------------------------------------------------------------------------
('editing', 'jump-cut', '跳切', 'jump cut',
 'Jump cut: cut ahead within the same setup, the subject jumps position, time compresses visibly.',
 '跳切：同一机位内向前跳剪，主体位置突变，时间被压掉。',
 'upinstudio:curated:2026-10 (category=Editing)', NULL),
('editing', 'match-cut', '匹配剪辑', 'match cut',
 'Match cut: join two shots on a shared shape, colour or movement so the jump reads as continuity.',
 '匹配剪辑：用相同的形状/颜色/动作把两镜接上，让跳越读作连续。',
 'upinstudio:curated:2026-10 (category=Editing)', NULL),
('editing', 'dissolve', '叠化', 'dissolve',
 'Dissolve: outgoing image fades under the incoming one, both briefly visible, time passes softly.',
 '叠化：前一画面淡出同时后一画面淡入，短暂共存。',
 'upinstudio:curated:2026-10 (category=Editing)', NULL),
('editing', 'fade', '淡入淡出', 'fade',
 'Fade: image rises from or sinks to solid black, marking a beginning or an end.',
 '淡入淡出：画面从黑场升起或沉入黑场，标记开始或结束。',
 'upinstudio:curated:2026-10 (category=Editing)', NULL),
('editing', 'whip-transition', '甩切', 'whip transition',
 'Whip transition: hand off between two shots on a fast blur, the motion itself carries the cut.',
 '甩切：用一次快速运动模糊接住两个镜头，由运动完成剪辑。',
 'upinstudio:curated:2026-10', NULL),
('editing', 'long-take', '长镜头', 'long take',
 'Long take: one continuous run with no cut, tension built by the unbroken real time.',
 '长镜头：一镜到底不剪，张力由不间断的实时感承担。',
 'upinstudio:curated:2026-10 (category=Editing)', NULL)
ON CONFLICT (kind, code) DO UPDATE
   SET name_zh            = EXCLUDED.name_zh,
       name_en            = EXCLUDED.name_en,
       prompt_fragment    = EXCLUDED.prompt_fragment,
       prompt_fragment_zh = EXCLUDED.prompt_fragment_zh,
       source_ref         = EXCLUDED.source_ref,
       note               = EXCLUDED.note,
       updated_at         = now();

ANALYZE cinematic_techniques;

COMMIT;
