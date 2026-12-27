"""画图标：近黑的圆角方块，一排样片，选中的那张是金色带星。用法：icon.py <输出.iconset>"""
import math, os, sys
from PIL import Image, ImageDraw
S = 1024
im = Image.new('RGBA', (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.rounded_rectangle((100, 100, 924, 924), 186, fill='#1c1c1e')
for x, y, c in ((196, 250, '#48484b'), (196, 536, '#5c5c60'), (532, 536, '#48484b')):
    d.rounded_rectangle((x, y, x + 296, y + 238), 34, fill=c)
d.rounded_rectangle((532, 250, 828, 488), 34, fill='#e9c46a')
p = [(680 + (84 if i % 2 == 0 else 35) * math.sin(i * math.pi / 5), 374 - (84 if i % 2 == 0 else 35) * math.cos(i * math.pi / 5)) for i in range(10)]
d.polygon(p, fill='#1c1c1e')
os.makedirs(sys.argv[1], exist_ok=True)
for n in (16, 32, 128, 256, 512):
    im.resize((n, n), Image.LANCZOS).save('%s/icon_%dx%d.png' % (sys.argv[1], n, n))
    im.resize((n * 2, n * 2), Image.LANCZOS).save('%s/icon_%dx%d@2x.png' % (sys.argv[1], n, n))
