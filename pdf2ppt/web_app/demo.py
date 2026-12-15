"""Original vector sample. No external PDFs, fonts, images or network requests."""

import math

import pymupdf as pdf


SIZE = (680, 804)
EXAMPLE_BOX = [36 / 680, 193 / 804, 644 / 680, 415 / 804]
INK = "192744"
BLUE = "325CDB"
GRAY = "41506B"


def rgb(value):
    return tuple(int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)) if value else None


def make_example(destination):
    with pdf.open() as document:
        for n in range(3):
            page = document.new_page(width=SIZE[0], height=SIZE[1])
            draw_page(page, n)
        document.save(destination, deflate=True, garbage=4)


def draw_page(page, n):
    def text(x, y, label, size=11, font="helv", color=INK, centered=False):
        if centered:
            x -= pdf.get_text_length(label, fontname=font, fontsize=size) / 2
        page.insert_text((x, y), label, fontname=font, fontsize=size, color=rgb(color))

    def line(x, y, u, v, color=GRAY, weight=1):
        page.draw_line((x, y), (u, v), color=rgb(color), width=weight)

    def rect(x, y, w, h, fill, border=None, rounded=0):
        page.draw_rect((x, y, x+w, y+h), color=rgb(border), fill=rgb(fill),
                       width=1 if border else 0, radius=rounded or None)

    def arrow(x, y, u, v):
        angle = math.atan2(v-y, u-x)
        ends = [(u-7*math.cos(angle+a), v-7*math.sin(angle+a)) for a in (-0.45, 0.45)]
        line(x, y, u, v, INK, 1.4)
        page.draw_polyline([ends[0], (u, v), ends[1]], fill=rgb(INK), color=None)

    def grid(x, y, colors, cell=14, rows=4, columns=4):
        for r in range(rows):
            for c in range(columns):
                rect(x + c*cell, y + r*cell, cell-2, cell-2, colors[(r*r + c + c*r) % len(colors)])

    def paragraph(x, y, content, width=276):
        words = content.split()
        row = ""
        for word in words:
            if pdf.get_text_length(row + " " + word, fontname="tiro", fontsize=12) > width:
                text(x, y, row, 12, "tiro", GRAY)
                y += 16.7
                row = ""
            row = (row + " " + word).strip()
        text(x, y, row, 12, "tiro", GRAY)

    text(52, 41, "COMPUTER VISION     /     RESEARCH NOTES", 9, "hebo", BLUE)
    text(561, 41, f"FIGURE   0{n+1}   /   03", 9, "helv", GRAY)
    line(52, 53, 628, 53, "B4C2D9", 0.8)
    titles = ["From image patches to visual tokens", "Attention across image regions", "Comparing patch representations"]
    text(52, 96, titles[n], 31, "tibo")
    paragraph(52, 126, [
        "A vision transformer splits an image into small, fixed-size patches. Each patch becomes a token. The encoder combines these tokens to build a representation of the scene.",
        "An attention map shows which parts of a scene influence the representation of a selected patch. Different attention heads can emphasize different spatial relationships.",
        "The plots below illustrate how a change in the number of patches affects the amount of information available at each stage. All values in this example are illustrative."
    ][n], 567)
    text(52, 185, ["1    Model overview", "2    Attention maps", "3    Patch size"][n], 16, "tibo")
    if n == 0:
        for x, label in [(99, "Input image"), (226, "Patches"), (365, "Transformer"), (510, "Features"), (602, "Output")]:
            text(x, 233, label, 12.5, "hebo", INK, True)
        rect(54, 265, 90, 86, "BBE8FF")
        page.draw_circle((117, 286), 11, color=None, fill=rgb("FFB74A"))
        page.draw_polyline([(54, 321), (80, 288), (113, 329), (144, 306),
                            (144, 351), (54, 351)], fill=rgb("4E91DA"), color=None)
        page.draw_polyline([(54, 339), (82, 313), (110, 333), (144, 309),
                            (144, 351), (54, 351)], fill=rgb("1D61B3"), color=None)
        for i in range(1, 3):
            line(54+i*30,265,54+i*30,351,"FFFFFF",1.1)
            line(54,265+i*86/3,144,265+i*86/3,"FFFFFF",1.1)
        arrow(152, 308, 178, 308)
        for i in range(9):
            x, y = 185+i%3*29, 267+i//3*29
            rect(x, y, 24, 24, ["BCE8FF","9ED5FC","FFCB73","6EAAE8","94C1F4",
                               "73B2E7","296CC7","4989DA","2766C4"][i])
        arrow(273, 308, 303, 308)
        for k, fill in [(2,"C1B4FF"),(1,"DBD5FF"),(0,"F0ECFF")]:
            rect(310+k*6, 259-k*6, 103, 110, fill, "7963D6", 0.09)
        rect(321, 272, 81, 31, "7657D6", None, 0.16)
        rect(321, 326, 81, 30, "D6CAFF", None, 0.16)
        text(362, 291, "Attention", 11, "hebo", "FFFFFF", True)
        text(362, 345, "MLP", 11, "hebo", "443483", True)
        arrow(362, 305, 362, 323)
        arrow(434, 308, 465, 308)
        grid(472, 272, ["97E1D0","40BDAD","15867E","C1F4E7","5DCFC0"], 19)
        arrow(554, 308, 577, 308)
        for k, length in enumerate([32, 17, 42, 26, 11]):
            rect(584, 276+k*14, length, 9, "F49531" if k == 2 else "FFCE8A")
        for x, label in [(99,"RGB"),(226,"3 x 3 grid"),(365,"Encoder stack"),(510,"Embedding"),(602,"Scores")]:
            text(x,391,label,10.5,"helv",GRAY,True)
    elif n == 1:
        for i, colors in enumerate([
            ["DCE5FB", "2366CF", "8FBDF4"], ["DBC9FF", "8760E3", "F2EDFF", "B797E9"],
            ["9EE6D8", "1F918C", "60CDB7", "DCFBF3", "7AD6C4"]]):
            grid(82 + i*190, 224, colors, 18, 8, 8)
            text(154+i*190, 391, f"Head {i+1}", 12, "hebo", INK, True)
    else:
        for k, color in enumerate(["3368E8","8C6BF0","31BCA7"]):
            x = 85+k*188
            line(x, 230, x, 365)
            line(x, 365, x+146, 365)
            for j in range(5):
                height = 14 + (j*22 + k*43) % 119
                rect(x+10+27*j, 365-height, 19, height, color)
            text(x+73, 390, f"Layer {k+1}", 12, "hebo", INK, True)
    caption = ["A patch-based visual encoder and its classification head.",
               "Example attention patterns for three heads.", "Illustrative activations at three depths."][n]
    text(52, 437, f"Figure {n+1}.", 12, "tibo")
    text(104, 437, caption, 12, "tiro", GRAY)
    line(52, 458, 628, 458,"D2DBEB",0.8)
    for i, (heading, intro, detail) in enumerate([
        ("Patch embeddings",
         "We begin by dividing the image into a regular grid. Each cell covers a distinct region of the input. A linear projection turns the pixels in every region into a vector of the same length.",
         "A position embedding records where each token came from. Without this signal the model would see a collection of patches with no explicit order. The sequence is then passed to the encoder."),
        ("Context and prediction",
         "Each attention layer mixes information from several regions. A patch that covers a mountain peak can attend to sky patches as well as to nearby parts of the same mountain.",
         "The final representation summarizes the input. A classification head maps this representation to a score for each possible class. These scores can then be compared across images.")
    ]):
        x = 52 + 301*i
        text(x, 493, heading, 16, "tibo")
        paragraph(x, 519, intro)
        paragraph(x, 621, detail)
    line(52, 750, 628, 750, "B4C2D9", 0.8)
    text(52, 771, "FigureSlide    /    Example document", 9, "helv", GRAY)
    text(621, 771, str(n + 1), 10)
