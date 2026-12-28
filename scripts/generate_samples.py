"""生成两份验收用示例课件（成员乙提供的测试素材生成脚本）。

参考《第1章 智能媒体计算 概论》的知识结构，精简为 9 页，便于快速测试建库：

- ``samples/智能媒体计算-第1章-示例课件.pptx``（9 张幻灯片，标题+正文占位符）
- ``samples/智能媒体计算-第1章-示例课件.pdf``（9 页，有文字层，A4，SimHei 中文字体）

两份课件内容一致，便于对比 PPTX / PDF 两种解析链路。

用法::

    python scripts/generate_samples.py

依赖：python-pptx、reportlab（仅生成 PDF 时需要）。
"""

from __future__ import annotations

from html import escape
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = BASE_DIR / "samples"

COURSE_TITLE = "第1章 智能媒体计算 概论"
COURSE_SUBTITLE = "课程示例课件（精简版，用于解析与建库测试）"
FILE_STEM = "智能媒体计算-第1章-示例课件"

# (标题, [要点...])；第一项是封面
SLIDES: list[tuple[str, list[str]]] = [
    (
        COURSE_TITLE,
        [
            COURSE_SUBTITLE,
            "适用课程：智能媒体计算",
            "内容参考课程第一章，仅保留便于测试的核心知识点",
        ],
    ),
    (
        "智能媒体计算的定义",
        [
            "智能媒体计算利用多媒体技术和人工智能技术，对文本、音频、图像、动画、图形、视频等媒体信息进行加工、分析和理解。",
            "它强调对多种媒体类型的统一处理，以及跨模态的关联与语义理解。",
            "典型应用包括媒体内容检索、内容生成、推荐与交互式媒体服务。",
        ],
    ),
    (
        "媒体的类型",
        [
            "感觉媒体：人可以直接感知的信息，如声音、图像、文字和气味等。",
            "表示媒体：信息的编码表示，如文本编码、图像格式和音频编码。",
            "显示媒体：输入与输出设备，如键盘、鼠标、显示器和扬声器。",
            "存储媒体与传输媒体：分别用于保存数据和传输数据，如磁盘、光纤和电缆。",
        ],
    ),
    (
        "多媒体技术的关键特性",
        [
            "多样性：信息的表达可以同时使用图、文、声、像等多种形式。",
            "交互性：用户可以参与信息的获取、操作与反馈过程。",
            "集成性：多种媒体在同一系统中统一采集、处理、存储与呈现。",
            "实时性：音视频的采集、传输与播放需要满足时延和同步要求。",
        ],
    ),
    (
        "数据压缩",
        [
            "必要性：未经压缩的图像、音频和视频数据量大，存储与传输成本高。",
            "可能性：数据中存在空间冗余、时间冗余和感知冗余。",
            "无损压缩可以完全恢复原始数据，有损压缩允许一定程度的失真。",
            "压缩方法需要在压缩率、计算复杂度和画质之间进行权衡。",
        ],
    ),
    (
        "常见音视频编码标准",
        [
            "H.264 兼容性好，压缩率适中，是广泛使用的视频编码标准。",
            "H.265 压缩率高于 H.264，但专利授权较复杂。",
            "AV1 是开源免专利费的编码标准，压缩效率高，但部分设备硬件解码支持不足。",
            "AAC-LC 是流媒体常用的音频编码，MP3 兼容性好，两者都属于有损压缩。",
        ],
    ),
    (
        "基于内容的检索",
        [
            "基于内容的检索根据媒体对象的语义与特征进行检索，例如图像中的颜色、纹理与形状。",
            "视频检索可以利用目标、镜头和运动特征，音频检索可以利用音色与节奏特征。",
            "与基于文本的检索相比，基于内容的检索直接使用媒体内容特征。",
        ],
    ),
    (
        "典型应用与趋势",
        [
            "短视频：生产成本低、碎片化传播，是智能媒体计算的典型应用。",
            "AIGC：文生图、文生视频、语音合成与数字人。",
            "多模态大模型推动图文音视频的统一理解与生成。",
            "边缘计算与端云协同有助于降低交互时延。",
        ],
    ),
    (
        "本章小结",
        [
            "智能媒体计算是多媒体技术与人工智能技术的结合。",
            "媒体可分为感觉媒体、表示媒体、显示媒体、存储媒体和传输媒体。",
            "多媒体技术具有多样性、交互性、集成性和实时性。",
            "数据压缩、音视频编码和基于内容的检索是智能媒体处理的基础。",
        ],
    ),
]


def build_pptx(path: Path) -> None:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    for index, (title, bullets) in enumerate(SLIDES):
        if index == 0:
            slide = prs.slides.add_slide(prs.slide_layouts[0])
            slide.shapes.title.text = title
            slide.shapes.title.text_frame.paragraphs[0].font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
            if len(slide.placeholders) > 1:
                slide.placeholders[1].text = bullets[0]
            box = slide.shapes.add_textbox(Inches(1.5), Inches(5.0), Inches(10.3), Inches(1.2))
            frame = box.text_frame
            frame.text = "；".join(bullets[1:])
            frame.paragraphs[0].font.size = Pt(14)
            continue

        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = title
        slide.shapes.title.text_frame.paragraphs[0].font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
        body = slide.placeholders[1].text_frame
        body.clear()
        for i, bullet in enumerate(bullets):
            paragraph = body.paragraphs[0] if i == 0 else body.add_paragraph()
            paragraph.text = bullet
            paragraph.level = 0
            paragraph.font.size = Pt(18)

    path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(path))


def build_pdf(path: Path) -> None:
    font_path = Path(r"C:\Windows\Fonts\simhei.ttf")
    if not font_path.exists():
        raise FileNotFoundError(f"缺少中文字体：{font_path}")
    pdfmetrics.registerFont(TTFont("SimHei", str(font_path)))

    title_style = ParagraphStyle(
        "Title", fontName="SimHei", fontSize=20, leading=28, spaceAfter=6, textColor="#1f4e79"
    )
    sub_style = ParagraphStyle(
        "SubTitle", fontName="SimHei", fontSize=12, leading=18, textColor="#555555"
    )
    head_style = ParagraphStyle(
        "Heading", fontName="SimHei", fontSize=16, leading=24, spaceBefore=6, spaceAfter=8, textColor="#1f4e79"
    )
    body_style = ParagraphStyle(
        "Body", fontName="SimHei", fontSize=11, leading=20, leftIndent=12, firstLineIndent=-12
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=2.2 * cm,
        rightMargin=2.2 * cm,
        topMargin=2.0 * cm,
        bottomMargin=2.0 * cm,
        title=COURSE_TITLE,
        author="课程示例课件",
    )

    story = []
    for index, (title, bullets) in enumerate(SLIDES):
        if index > 0:
            story.append(PageBreak())
        if index == 0:
            story.append(Paragraph(escape(title), title_style))
            story.append(Spacer(1, 8))
            story.append(Paragraph(escape(bullets[0]), sub_style))
            story.append(Spacer(1, 8))
            for bullet in bullets[1:]:
                story.append(Paragraph("• " + escape(bullet), body_style))
        else:
            story.append(Paragraph(escape(title), head_style))
            for bullet in bullets:
                story.append(Paragraph("• " + escape(bullet), body_style))
    doc.build(story)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pptx_path = OUT_DIR / f"{FILE_STEM}.pptx"
    pdf_path = OUT_DIR / f"{FILE_STEM}.pdf"
    build_pptx(pptx_path)
    build_pdf(pdf_path)
    print(f"已生成：{pptx_path}")
    print(f"已生成：{pdf_path}")
    print(f"共 {len(SLIDES)} 张幻灯片 / {len(SLIDES)} 页 PDF")


if __name__ == "__main__":
    main()
