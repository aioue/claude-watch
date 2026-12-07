"""Turn `tmux capture-pane -p -e` output into a dark HTML page.

Usage: ansi2html.py INPUT.txt OUTPUT.html

Handles 24-bit colour (38;2 and 48;2), bold, dim, italic, underline and the 16 basic colours.
Stdlib only.
"""
import html, re, sys
SGR = re.compile(r"\x1b\[([0-9;]*)m")
BASIC = {30:"#262624",31:"#E0547F",32:"#9DC55A",33:"#D6CD82",34:"#6EC3D6",35:"#A68BE0",36:"#6EC3D6",37:"#E8E6DF",90:"#85816C"}
def css(st):
    out=[]
    if st.get("fg"): out.append(f"color:{st['fg']}")
    if st.get("bg"): out.append(f"background:{st['bg']}")
    if st.get("b"): out.append("font-weight:700")
    if st.get("d"): out.append("opacity:.6")
    if st.get("i"): out.append("font-style:italic")
    if st.get("u"): out.append("text-decoration:underline")
    return ";".join(out)
def line(s, st):
    parts=[]; pos=0
    for m in SGR.finditer(s):
        if m.start()>pos: parts.append((s[pos:m.start()], css(st)))
        codes=[int(c) if c else 0 for c in m.group(1).split(";")]
        i=0
        while i<len(codes):
            c=codes[i]
            if c==0: st.clear()
            elif c==1: st["b"]=1
            elif c==2: st["d"]=1
            elif c==3: st["i"]=1
            elif c==4: st["u"]=1
            elif c==22: st.pop("b",None); st.pop("d",None)
            elif c==39: st.pop("fg",None)
            elif c==49: st.pop("bg",None)
            elif c in (38,48) and i+4<len(codes) and codes[i+1]==2:
                st["fg" if c==38 else "bg"]="#%02x%02x%02x"%tuple(codes[i+2:i+5]); i+=4
            elif c in (38,48) and i+2<len(codes) and codes[i+1]==5: i+=2
            elif c in BASIC: st["fg"]=BASIC[c]
            elif 40<=c<=47: st["bg"]=BASIC.get(c-10)
            i+=1
        pos=m.end()
    parts.append((s[pos:], css(st)))
    return "".join(f'<span style="{c}">{html.escape(t)}</span>' if c else html.escape(t) for t,c in parts if t)
st={}
rows=[line(l.rstrip("\n"), st) for l in open(sys.argv[1], encoding="utf-8")]
while rows and not re.sub("<[^>]+>","",rows[-1]).strip(): rows.pop()
page=f"""<!doctype html><meta charset=utf-8><title>claude-watch</title><style>
body{{margin:0;background:#1a1a18}}pre{{margin:0;padding:18px 22px;background:#262624;color:#E8E6DF;
font:13px/1.32 'SF Mono',Menlo,ui-monospace,monospace;white-space:pre;display:inline-block}}</style>
<pre>{chr(10).join(rows)}</pre>"""
open(sys.argv[2], "w", encoding="utf-8").write(page)
