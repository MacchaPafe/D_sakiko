from random import randint
from log import get_logger
from live2d_support.motion_semantics import build_downloaded_v2_standard_motions

logger = get_logger(__name__)

tool_name_chi_mapping={
    "list_directory":"列出目录",
    "read_file_content":"读取文件",
    "grep_search_in_file":"搜索文件中的关键词",
    "export_document":"导出文档",
    "change_character_live2d":"更换立绘",
    "web_search":"网页搜索",
    "read_url":"读取网页",
    "deepseek_web_search":"搜索命中",
    "deepseek_read_url":"读取网页",
    "deepseek_citations":"回答引用",
    "get_weather":"查询天气",
    "get_current_datetime":"获取当前日期和时间",
    "get_system_hardware_status":"获取系统硬件状态",
    "start_lottery":"抽签",
    "list_theater_scripts": "查询小剧场",
    "create_theater_script": "新建小剧场",
    "continue_theater_script": "续写小剧场",
    "fetch_all_live2d_models":"获取角色所有模型",
}

dialogWindowDefaultCss = f'''
        QWidget {{
            background-color: "#F0F4F9";
            color: "#7799CC";
        }}
        QDialog {{
            background-color: "#F0F4F9";
            color: "#7799CC";
        }}
        /* ================= 2. 卡片化容器 (GroupBox & Dialog) ================= */
        /* Fluent 风格的核心：白色悬浮卡片 */
        QGroupBox{{
            background-color: #FFFFFF; /* 纯白背景 */
            border: 1px solid #E5E5E5; /* 极细的灰色边框 */
            border-radius: 8px;        /* 较大的圆角 */
        }}

        QGroupBox {{
            margin-top: 50px; /* 留出标题空间 */
        }}

        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 10px;
            top: 5px;
            color: "#7799CC";
            background-color: transparent;
        }}

        QPushButton {{
            background-color: #FFFFFF;
            border: 1px solid #D0D0D0;
            border-bottom: 1px solid #C0C0C0; /* 底部厚一点模拟立体感 */
            border-radius: 4px;
            color: "#7799CC";
            padding: 5px 15px;
        }}

        QPushButton:hover {{
            background-color: #F9F9F9;
            border-color: #C0C0C0;
        }}

        QPushButton:pressed {{
            background-color: #F0F0F0;
            border-top: 1px solid #C0C0C0; /* 按下时阴影反转 */
            border-bottom: 1px solid #D0D0D0;
            color: "#5F6368";
        }}
        
        QPushButton:disabled {{
            background-color: #E0E0E0;
            color: #D0D0D0;
            border-color: #E0E0E0;
        }}
        
        QLabel {{
            background-color: transparent; /* 标签背景透明 */
    
            padding: 5px 0; /* 增加内边距，使标签不显得拥挤 */
            color: #7799CC

        }}
        QToolButton {{
            color: #7799CC;
            background-color: transparent;
            border: none;
            border-radius: 4px;
        }}

        QToolButton:hover {{
            background-color: rgba(0, 0, 0, 0.05);
        }}
        
        QScrollBar:vertical {{
            border: none;
            background: #CAD4E4;
            width: 6px;
            margin: 0px 0px 0px 0px;
        }}

        QScrollBar::handle:vertical {{
            background: #7799CC;
            min-height: 20px;
            border-radius: 3px;
        }}

        QScrollBar::handle:vertical:hover {{
            background: #5F88BB;
        }}
        
        QListWidget {{
            background-color: #FFFFFF;
            border: 4px solid #E5E5E5;
            border-radius: 8px;
        }}
        '''

# 每位角色都维护日文称呼，即使与显示名相同。剧本按子串匹配，日文全名含简称时无需重复列出。
char_info_json={
  "香澄": {
    "jp_aliases": ["香澄"],
    "theme_color": "#FF5522",
    "bestdori_index": 1,
    "romaji": "kasumi",
    "full_name": "户山香澄（戸山香澄-Poppin'Party）"
  },
  "多惠": {
    "jp_aliases": ["たえ"],
    "theme_color": "#0077DD",
    "bestdori_index": 2,
    "romaji": "tae",
    "full_name": "花园多惠（花園たえ-Poppin'Party）"
  },
  "里美": {
    "jp_aliases": ["りみ"],
    "theme_color": "#FF55BB",
    "bestdori_index": 3,
    "romaji": "rimi",
    "full_name": "牛込里美（牛込りみ-Poppin'Party）"
  },
  "沙绫": {
    "jp_aliases": ["沙綾"],
    "theme_color": "#FFA30F",
    "bestdori_index": 4,
    "romaji": "saaya",
    "full_name": "山吹沙绫（山吹沙綾-Poppin'Party）"
  },
  "有咲": {
    "jp_aliases": ["有咲"],
    "theme_color": "#AA66DD",
    "bestdori_index": 5,
    "romaji": "arisa",
    "full_name": "市谷有咲（市ヶ谷有咲-Poppin'Party）"
  },
  "美竹兰": {
    "jp_aliases": ["蘭"],
    "theme_color": "#EE0022",
    "bestdori_index": 6,
    "romaji": "ran",
    "full_name": "美竹兰（美竹蘭-Afterglow）"
  },
  "摩卡": {
    "jp_aliases": ["モカ"],
    "theme_color": "#00CCAA",
    "bestdori_index": 7,
    "romaji": "moca",
    "full_name": "青叶摩卡（青葉モカ-Afterglow）"
  },
  "绯玛丽": {
    "jp_aliases": ["ひまり"],
    "theme_color": "#FF9999",
    "bestdori_index": 8,
    "romaji": "himari",
    "full_name": "上原绯玛丽（上原ひまり-Afterglow）"
  },
  "巴": {
    "jp_aliases": ["巴"],
    "theme_color": "#BB0033",
    "bestdori_index": 9,
    "romaji": "tomoe",
    "full_name": "宇田川巴（宇田川巴-Afterglow）"
  },
  "羽泽鸫": {
    "jp_aliases": ["つぐみ"],
    "theme_color": "#FFEE88",
    "bestdori_index": 10,
    "romaji": "tsugumi",
    "full_name": "羽泽鸫（羽沢つぐみ-Afterglow）"
  },
  "弦卷心": {
    "jp_aliases": ["こころ"],
    "theme_color": "#FFEE22",
    "bestdori_index": 11,
    "romaji": "kokoro",
    "full_name": "弦卷心（弦巻こころ-Hello, Happy World!）"
  },
  "濑田薰": {
    "jp_aliases": ["薫"],
    "theme_color": "#AA33CC",
    "bestdori_index": 12,
    "romaji": "kaoru",
    "full_name": "濑田薰（瀬田薫-Hello, Happy World!）"
  },
  "育美": {
    "jp_aliases": ["はぐみ"],
    "theme_color": "#FF9922",
    "bestdori_index": 13,
    "romaji": "hagumi",
    "full_name": "北泽育美（北沢はぐみ-Hello, Happy World!）"
  },
  "花音": {
    "jp_aliases": ["花音"],
    "theme_color": "#44DDFF",
    "bestdori_index": 14,
    "romaji": "kanon",
    "full_name": "松原花音（松原花音-Hello, Happy World!）"
  },
  "美咲": {
    "jp_aliases": ["美咲"],
    "theme_color": "#006699",
    "bestdori_index": 15,
    "romaji": "misaki",
    "full_name": "奥泽美咲（奥沢美咲-Hello, Happy World!）"
  },
  "丸山彩": {
    "jp_aliases": ["彩"],
    "theme_color": "#FF88BB",
    "bestdori_index": 16,
    "romaji": "aya",
    "full_name": "丸山彩（丸山彩-Pastel*Palettes）"
  },
  "日菜": {
    "jp_aliases": ["日菜"],
    "theme_color": "#55DDEE",
    "bestdori_index": 17,
    "romaji": "hina",
    "full_name": "冰川日菜（氷川日菜-Pastel*Palettes）"
  },
  "千圣": {
    "jp_aliases": ["千聖"],
    "theme_color": "#FFEEAA",
    "bestdori_index": 18,
    "romaji": "chisato",
    "full_name": "白鹭千圣（白鷺千聖-Pastel*Palettes）"
  },
  "麻弥": {
    "jp_aliases": ["麻弥"],
    "theme_color": "#99DD88",
    "bestdori_index": 19,
    "romaji": "mami",
    "full_name": "大和麻弥（大和麻弥-Pastel*Palettes）"
  },
  "伊芙": {
    "jp_aliases": ["イヴ"],
    "theme_color": "#DDBBFF",
    "bestdori_index": 20,
    "romaji": "eve",
    "full_name": "若宫伊芙（若宮イヴ-Pastel*Palettes）"
  },
  "友希那": {
    "jp_aliases": ["友希那"],
    "theme_color": "#881188",
    "bestdori_index": 21,
    "romaji": "yukina",
    "full_name": "凑友希那（湊友希那-Roselia）"
  },
  "纱夜": {
    "jp_aliases": ["紗夜"],
    "theme_color": "#00AABB",
    "bestdori_index": 22,
    "romaji": "sayo",
    "full_name": "冰川纱夜（氷川紗夜-Roselia）"
  },
  "莉莎": {
    "jp_aliases": ["リサ"],
    "theme_color": "#DD2200",
    "bestdori_index": 23,
    "romaji": "lisa",
    "full_name": "今井莉莎（今井リサ-Roselia）"
  },
  "亚子": {
    "jp_aliases": ["あこ"],
    "theme_color": "#DD0088",
    "bestdori_index": 24,
    "romaji": "ako",
    "full_name": "宇田川亚子（宇田川あこ-Roselia）"
  },
  "燐子": {
    "jp_aliases": ["燐子"],
    "theme_color": "#BBBBBB",
    "bestdori_index": 25,
    "romaji": "rinko",
    "full_name": "白金燐子（白金燐子-Roselia）"
  },
  "真白": {
    "jp_aliases": ["ましろ"],
    "theme_color": "#6677CC",
    "bestdori_index": 26,
    "romaji": "mashiro",
    "full_name": "仓田真白（倉田ましろ-Morfonica）"
  },
  "透子": {
    "jp_aliases": ["透子"],
    "theme_color": "#EE6666",
    "bestdori_index": 27,
    "romaji": "toko",
    "full_name": "桐谷透子（桐ヶ谷透子-Morfonica）"
  },
  "七深": {
    "jp_aliases": ["七深"],
    "theme_color": "#EE7744",
    "bestdori_index": 28,
    "romaji": "nanami",
    "full_name": "广町七深（広町七深-Morfonica）"
  },
  "筑紫": {
    "jp_aliases": ["つくし"],
    "theme_color": "#EE7788",
    "bestdori_index": 29,
    "romaji": "tsukushi",
    "full_name": "二叶筑紫（二葉つくし-Morfonica）"
  },
  "瑠唯": {
    "jp_aliases": ["瑠唯"],
    "theme_color": "#669988",
    "bestdori_index": 30,
    "romaji": "rui",
    "full_name": "八潮瑠唯（八潮瑠唯-Morfonica）"
  },
  "layer": {
    "jp_aliases": ["レイヤ", "和奏レイ"],
    "theme_color": "#CC0000",
    "bestdori_index": 31,
    "romaji": "layer",
    "full_name": "和奏瑞依（layer-Raise A Suilen）"
  },
  "六花": {
    "jp_aliases": ["六花", "ロック", "lock"],
    "theme_color": "#AAEE22",
    "bestdori_index": 32,
    "romaji": "lock",
    "full_name": "朝日六花（lock-Raise A Suilen）"
  },
  "msk": {
    "jp_aliases": ["マスキング", "ますき", "masking"],
    "theme_color": "#EEBB44",
    "bestdori_index": 33,
    "romaji": "masking",
    "full_name": "佐藤益木（masking-Raise A Suilen）"
  },
  "pareo": {
    "jp_aliases": ["パレオ", "令王那"],
    "theme_color": "#FF99BB",
    "bestdori_index": 34,
    "romaji": "pareo",
    "full_name": "鳰原令王那（pareo-Raise A Suilen）"
  },
  "chu2": {
    "jp_aliases": ["チュチュ", "知由", "chu²"],
    "theme_color": "#00BBFF",
    "bestdori_index": 35,
    "romaji": "chuchu",
    "full_name": "珠手知由（chu²-Raise A Suilen）"
  },
  "灯": {
    "jp_aliases": ["燈"],
    "theme_color": "#77BBDD",
    "bestdori_index": 36,
    "romaji": "tomori",
    "full_name": "高松灯（高松燈-MyGO!!!!!）"
  },
  "爱音": {
    "jp_aliases": ["愛音"],
    "theme_color": "#FF8899",
    "bestdori_index": 37,
    "romaji": "anon",
    "full_name": "千早爱音（千早愛音-MyGO!!!!!）"
  },
  "乐奈": {
    "jp_aliases": ["楽奈"],
    "theme_color": "#77DD77",
    "bestdori_index": 38,
    "romaji": "rana",
    "full_name": "要乐奈（要楽奈-MyGO!!!!!）"
  },
  "素世": {
    "jp_aliases": ["そよ"],
    "theme_color": "#FFDD88",
    "bestdori_index": 39,
    "romaji": "soyo",
    "full_name": "长崎素世（長崎そよ-MyGO!!!!!）"
  },
  "立希": {
    "jp_aliases": ["立希"],
    "theme_color": "#7777AA",
    "bestdori_index": 40,
    "romaji": "taki",
    "full_name": "椎名立希（椎名立希-MyGO!!!!!）"
  },
  "初华": {
    "jp_aliases": ["初華"],
    "theme_color": "#BB9955",
    "bestdori_index": 337,
    "romaji": "uika",
    "full_name": "三角初华（三角初華-Ave Mujica）"
  },
  "若叶睦": {
    "jp_aliases": ["睦"],
    "theme_color": "#779977",
    "bestdori_index": 338,
    "romaji": "mutsumi",
    "full_name": "若叶睦（若葉睦-Ave Mujica）"
  },
  "海铃": {
    "jp_aliases": ["海鈴"],
    "theme_color": "#335566",
    "bestdori_index": 339,
    "romaji": "umiri",
    "full_name": "八幡海铃（八幡海鈴-Ave Mujica）"
  },
  "喵梦": {
    "jp_aliases": ["にゃむ"],
    "theme_color": "#AA4477",
    "bestdori_index": 340,
    "romaji": "nyamu",
    "full_name": "祐天寺喵梦（祐天寺にゃむ-Ave Mujica）"
  },
  "祥子": {
    "jp_aliases": ["祥子"],
    "theme_color": "#7799CC",
    "bestdori_index": 341,
    "romaji": "sakiko",
    "full_name": "丰川祥子（豊川祥子-Ave Mujica）"
  },
  "阿拉蕾": {
    "jp_aliases": ["あられ"],
    "theme_color": "#FFEE55",
    "bestdori_index": None,
    "romaji": "arale",
    "full_name": "仲町阿拉蕾（仲町あられ-夢限大MewType）"
  },
  "野乃花": {
    "jp_aliases": ["ののか"],
    "theme_color": "#FFBBCC",
    "bestdori_index": None,
    "romaji": "nonoka",
    "full_name": "宫永野乃花（宮永ののか-夢限大MewType）"
  },
  "律": {
    "jp_aliases": ["律"],
    "theme_color": "#4477CC",
    "bestdori_index": None,
    "romaji": "ritsu",
    "full_name": "峰月律（峰月律-夢限大MewType）"
  },
  "都子": {
    "jp_aliases": ["都子"],
    "theme_color": "#9977CC",
    "bestdori_index": None,
    "romaji": "miyako",
    "full_name": "藤都子（藤都子-夢限大MewType）"
  },
  "由乃": {
    "jp_aliases": ["ユノ"],
    "theme_color": "#EE5577",
    "bestdori_index": None,
    "romaji": "yuno",
    "full_name": "千石由乃（千石ユノ-夢限大MewType）"
  },
  "萤": {
    "jp_aliases": ["蛍"],
    "theme_color": "#99FF99",
    "bestdori_index": None,
    "romaji": "hotaru",
    "full_name": "汐见萤（汐見蛍-millsage）"
  },
  "枣": {
    "jp_aliases": ["なつめ"],
    "theme_color": "#FF4444",
    "bestdori_index": None,
    "romaji": "natsume",
    "full_name": "伊泽枣（伊沢なつめ-millsage）"
  },
  "凪": {
    "jp_aliases": ["凪"],
    "theme_color": "#5555FF",
    "bestdori_index": None,
    "romaji": "nagi",
    "full_name": "琴平凪（琴平凪-millsage）"
  },
  "茉幌": {
    "jp_aliases": ["まほろ"],
    "theme_color": "#77FFFF",
    "bestdori_index": None,
    "romaji": "mahoro",
    "full_name": "滨崎茉幌（浜崎まほろ-millsage）"
  },
  "朋花": {
    "jp_aliases": ["朋花"],
    "theme_color": "#EE99EE",
    "bestdori_index": None,
    "romaji": "houka",
    "full_name": "和泉朋花（和泉朋花-millsage）"
  },
  "蕾叶": {
    "jp_aliases": ["蕾叶"],
    "theme_color": "#FF7700",
    "bestdori_index": None,
    "romaji": "raika",
    "full_name": "须贺蕾叶（須賀蕾叶-一家Dumb Rock!）"
  },
  "心玖": {
    "jp_aliases": ["心玖"],
    "theme_color": "#22CCFF",
    "bestdori_index": None,
    "romaji": "miku",
    "full_name": "马桥心玖（馬橋心玖-一家Dumb Rock!）"
  },
  "蓬咲": {
    "jp_aliases": ["蓬咲"],
    "theme_color": "#448888",
    "bestdori_index": None,
    "romaji": "yomogi",
    "full_name": "矢仓蓬咲（矢倉蓬咲-一家Dumb Rock!）"
  },
  "千樱梨": {
    "jp_aliases": ["ちえり"],
    "theme_color": "#FF55AA",
    "bestdori_index": None,
    "romaji": "chieri",
    "full_name": "梅里千樱梨（梅里ちえり-一家Dumb Rock!）"
  },
  "宁月": {
    "jp_aliases": ["寧月"],
    "theme_color": "#9999FF",
    "bestdori_index": None,
    "romaji": "shizuku",
    "full_name": "四宫宁月（四宮寧月-一家Dumb Rock!）"
  },
  "Mortis": {
    "jp_aliases": ["モーティス"],
    "theme_color": "#779977",
    "bestdori_index": None,
    "romaji": "mortis",
    "full_name": "Mortis（モーティス）"
  },
  "真奈": {
    "jp_aliases": ["真奈"],
    "theme_color": "#C47143",
    "bestdori_index": None,
    "romaji": "mana",
    "full_name": "真奈（真奈）"
  },
  "薇欧拉": {
    "jp_aliases": ["ビオラ"],
    "theme_color": "#7FECCC",
    "bestdori_index": None,
    "romaji": "viola",
    "full_name": "薇欧拉（ビオラ）"
  },
  "Bell": {
    "jp_aliases": ["ベル"],
    "theme_color": "#F88F55",
    "bestdori_index": None,
    "romaji": "bell",
    "full_name": "Bell（ベル）"
  },
  "Popo": {
    "jp_aliases": ["ポポ"],
    "theme_color": "#BCD6F8",
    "bestdori_index": None,
    "romaji": "popo",
    "full_name": "Popo（ポポ）"
  },
  "梦限大经纪人": {
    "jp_aliases": ["マネージャー"],
    "theme_color": "#7799CC",
    "bestdori_index": None,
    "romaji": "yumemita_manager",
    "full_name": "梦限大经纪人（マネージャー）"
  }
}

# 下载器展示分组，不代表角色所属乐队；不从 full_name 推断此顺序。
DOWNLOADER_OTHERS_CHARACTER_IDS = (
    "mortis", "mana", "viola", "bell", "popo", "yumemita_manager",
)

def downloadable_character_names() -> list[str]:
    """返回具有有效 Bestdori 角色编号的可下载角色名称。"""

    return [
        character_name
        for character_name, info in char_info_json.items()
        if isinstance(info.get("bestdori_index"), int)
    ]
SINGLE_CHAT_COMBO_CSS = """
QComboBox {
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-bottom: 2px solid #D1D1D1;
    border-radius: 4px;
    color: #5F6368;
    padding: 6px 28px 6px 10px;
    min-height: 24px;
}

QComboBox:hover {
    background-color: #FDFDFD;
    border-bottom: 2px solid #7799CC;
}

QComboBox:focus {
    background-color: #FFFFFF;
    border: 2px solid #7799CC;
}

QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background: transparent;
}

QComboBox::down-arrow {
    image: none;
    width: 0;
    height: 0;
    border-left: 5px solid transparent;
    border-right: 5px solid transparent;
    border-top: 6px solid #6D7B8D;
    margin-right: 8px;
}
"""

SINGLE_CHAT_COMBO_VIEW_CSS = """
QAbstractItemView,
QListView#singleChatCharacterComboView {
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-radius: 4px;
    padding: 4px;
    outline: none;
    margin-top: 4px;
    selection-background-color: #E9F1FB;
    selection-color: #2E4A6B;
}

QAbstractItemView::item,
QListView#singleChatCharacterComboView::item {
    height: 32px;
    border-radius: 4px;
    padding-left: 8px;
    color: #5F6368;
    background-color: transparent;
    border: none;
}

QAbstractItemView::item:hover,
QAbstractItemView::item:selected,
QListView#singleChatCharacterComboView::item:hover,
QListView#singleChatCharacterComboView::item:selected {
    background-color: #E9F1FB;
    color: #2E4A6B;
    border: none;
}
"""

SINGLE_CHAT_DIALOG_CSS = (
    dialogWindowDefaultCss
    + SINGLE_CHAT_COMBO_CSS
    + SINGLE_CHAT_COMBO_VIEW_CSS
)


class CurrentConfig:
    selected_existing_character:str="kasumi"
    selected_existing_character_name:str="香澄"
    bestdori_chara_index:int=1
    bestdori_char_name:str="香澄"
    download_for_existing_char:bool=True

    def __call__(self):
        logger.debug(
            "选择的包内角色：%s %s",
            self.selected_existing_character,
            self.selected_existing_character_name,
        )
        logger.debug("Bestdori 角色编号：%s %s", self.bestdori_chara_index, self.bestdori_char_name)
        logger.debug("为已存在角色下载：%s", self.download_for_existing_char)

import os,shutil,glob,json
from pathlib import Path
import tempfile


class AddCostume:
    @staticmethod
    def add_costume_for_existed_char(char_folder_name: str,internal_live2d_name: str,costume_name: str):
        """已有角色的首个模型成为默认模型，后续服装保存到额外模型目录。"""
        character = Path("../live2d_related") / char_folder_name
        if not character.is_dir():
            raise FileNotFoundError(f"角色目录不存在：{char_folder_name}")
        default = character / "live2D_model"
        models = sorted(
            (p for p in default.rglob("*.json")
             if p.is_file() and p.name.lower().endswith((".model.json", ".model3.json"))),
            key=lambda p: (len(p.parts), str(p)),
        )
        parent = character / ("extra_model" if models else "live2D_model")
        parent.mkdir(exist_ok=True)
        target = parent / costume_name
        index = 2
        while target.exists():
            target = parent / f"{costume_name}_{index}"
            index += 1
        # V3 默认模型不能作为 V2 配置模板，直接从本次资源生成 V2 配置。
        template = next((p for p in models if p.name.lower().endswith(".model.json")), None)
        with tempfile.TemporaryDirectory(prefix=".v2-install-", dir=str(parent)) as stage:
            ready = Path(stage) / "model"
            ready.mkdir()
            AddCostume._write_downloaded_v2_model(internal_live2d_name, ready, template)
            ready.rename(target)
        return str(target.resolve())

    @staticmethod
    def _write_downloaded_v2_model(live2d_name, destination, template=None):
        """复制下载资源，并沿用 V2 模板或独立生成项目标准模型配置。"""
        cache = Path("./.model_download_cache") / live2d_name
        if not cache.is_dir():
            raise FileNotFoundError(f"未找到已下载服装的缓存文件夹：{cache}")
        mocs = sorted(cache.glob("*.moc"))
        physics = sorted(cache.glob("*.physics.json"))
        textures = sorted((cache / "textures").glob("*.png"))
        motions = sorted((cache / "motions").glob("*.mtn"))
        expressions = sorted((cache / "expressions").glob("*.exp.json"))
        if not mocs or not textures:
            raise ValueError("下载的 V2 模型缺少 moc 或贴图文件")
        if template is not None:
            data = json.loads(template.read_text(encoding="utf-8"))
            for pattern in ("*.mtn", "*.exp.json"):
                for file in template.parent.glob(pattern):
                    shutil.copy2(file, destination / file.name)
            model_name = template.name
        else:
            data = {
                "motions": build_downloaded_v2_standard_motions(
                    [file.name for file in motions],
                    fallback_file_name=motions[randint(0, len(motions) - 1)].name if motions else None,
                ),
                "expressions": [
                    {"name": "idle" if file.name == "idle01.exp.json" else file.name[:-len(".exp.json")],
                     "file": file.name}
                    for file in expressions
                ],
            }
            model_name = "3.model.json"
        for file in mocs + physics + textures + motions + expressions:
            shutil.copy2(file, destination / file.name)
        data["model"] = mocs[0].name
        data["textures"] = [file.name for file in textures]
        if physics:
            data["physics"] = physics[0].name
            if template is None or "physics_v2" in data:
                data["physics_v2"] = {"file": physics[0].name}
        else:
            data.pop("physics", None)
            data.pop("physics_v2", None)
        (destination / model_name).write_text(
            json.dumps(data, indent=4, ensure_ascii=False), encoding="utf-8",
        )

    @staticmethod
    def add_costume_for_new_character(character_ui_name,character_folder_name,live2d_name):
        if os.path.exists(f"../live2d_related/{character_folder_name}"):
            raise FileExistsError(f"角色{character_folder_name}已存在，无法作为新角色添加服装!")
        if not os.path.exists(f"./.model_download_cache/{live2d_name}"):    #检查缓存文件夹是否存在
            raise FileNotFoundError(f"未找到已下载服装的缓存文件夹，下载过程可能出现了某些未知错误:./.model_download_cache/{live2d_name}!")
        os.makedirs(f"../live2d_related/{character_folder_name}")
        with open(f"../live2d_related/{character_folder_name}/name.txt",'w',encoding='utf-8') as f:
            f.write(character_ui_name)
        with open(f"../live2d_related/{character_folder_name}/character_description.txt",'w',encoding='utf-8') as f:
            f.write("你精通角色扮演，你要扮演BangDream角色: "+char_info_json[character_ui_name]["full_name"]+"当用户提到一些和角色相关的信息，但你并不了解具体情况时（比如，角色的兴趣爱好、喜欢的食物等），请调用web_search工具去获取信息。")
        save_model_folder_path=f"../live2d_related/{character_folder_name}/live2D_model"
        os.makedirs(save_model_folder_path)
        AddCostume._write_downloaded_v2_model(live2d_name, Path(save_model_folder_path))

        #创建reference_audio内的空文件夹
        os.makedirs(f"../reference_audio/{character_folder_name}",exist_ok=True)
        os.makedirs(f"../reference_audio/{character_folder_name}/GPT-SoVITS_models",exist_ok=True)
        with open(f"../reference_audio/{character_folder_name}/GPT-SoVITS_models/在这里放入角色的GPT-SoVITS模型（.pth和.ckpt）",'w',encoding='utf-8') as f:
            f.write('')
        with open(f"../reference_audio/{character_folder_name}/QT_style.json",'w',encoding='utf-8') as f:
            f.write('''QWidget {
                    color: #7799CC;
                    }''')
        with open(f"../reference_audio/{character_folder_name}/reference_audio_language.txt",'w',encoding='utf-8') as f:
            f.write('''#填写说明：只需把下面的数字3修改为其他数字即可，范围为1-11，分别对应你的参考音频语言为   1：中文  2：英文  3：日文  4：粤语  5：韩文  6：中英混合  7：日英混合  8：粤英混合  9：韩英混合  10：多语种混合  11：多语种混合（粤语） 
#不能有任何其他内容，包括空格、换行、缩进等，否则会报错
3''')
        with open(f"../reference_audio/{character_folder_name}/reference_text.txt",'w',encoding='utf-8') as f:
            f.write('')
