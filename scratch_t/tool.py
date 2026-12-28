"""red: append all snippets named; stage: append one snippet & commit with matching hunks."""
import subprocess,sys,re
from pathlib import Path
def snippet(i):
    s=Path(f"scratch_t/{i}.py").read_text()
    head,body=s.split("\n",1)
    return Path(head[2:].strip()),body.strip("\n")+"\n"
def add(i):
    f,b=snippet(i); f.write_text(f.read_text().rstrip("\n")+"\n\n\n"+b); return f
def run(*a,**k): return subprocess.run(a,text=True,capture_output=True,**k)
cmd=sys.argv[1]
if cmd=="add":
    for i in sys.argv[2:]: add(i)
elif cmd=="commit":
    i,msg,src,pat=sys.argv[2:6]
    f=add(i)
    subprocess.run(["git","add",str(f)],check=True)
    for one in src.split(","):
        if pat=="*": subprocess.run(["git","add",one],check=True); continue
        d=run("git","diff","-U0",one).stdout
        parts=re.split(r"(?m)^(?=@@ )",d)
        keep=[h for h in parts[1:] if re.search(pat,h)]
        assert keep,(i,"no hunks"); print(i,len(keep),"of",len(parts)-1)
        r=run("git","apply","--cached","--unidiff-zero",input=parts[0]+"".join(keep)); assert r.returncode==0,r.stderr
    r=run("git","commit","-m",f"{msg} (#3155)")
    if r.returncode: print(r.stdout[-3000:],r.stderr[-3000:]); sys.exit(1)
    print(run("git","log","-1","--oneline").stdout,end="")
