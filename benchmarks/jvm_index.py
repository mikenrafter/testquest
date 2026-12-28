"""Measure JVM index cost with alternating engines and three retained samples.
Run in the pinned Nix shell; TQ_BENCH_HOME contains base/tq, tq/tq and corpus/.
Usage: python benchmarks/jvm_index.py <scenario>...
"""
import sys,time,statistics,os,subprocess,tempfile,shutil
from pathlib import Path
import json
RESULTS=[]
H=Path(os.environ.get("TQ_BENCH_HOME", Path.home()))
PY=sys.executable
ENV=dict(os.environ)
ENG={"base":H/"base/tq","new":H/"tq/tq"}
def git(d,*a): return subprocess.run(["git","-C",str(d),"-c","user.name=Benchmark","-c","user.email=benchmark@example.test","-c","commit.gpgsign=false",*a],capture_output=True,text=True,check=True).stdout.strip()
def timed(e,d,*a):
    with tempfile.TemporaryFile() as o, tempfile.TemporaryFile() as err:
        s=time.monotonic(); p=subprocess.Popen([PY,"-I",str(ENG[e]),*a],cwd=d,stdout=o,stderr=err,env=ENV)
        _,status,ru=os.wait4(p.pid,0); t=time.monotonic()-s; p.returncode=os.waitstatus_to_exitcode(status)
        o.seek(0); return t,ru.ru_maxrss/1024,p.returncode,o.read()
def both(label,d,*a,n=3):
    v={"base":[],"new":[]}; rss={"base":0,"new":0}; out={}; code={}
    for i in range(n):
        for e in (("base","new") if i%2==0 else ("new","base")):
            t,m,c,o=timed(e,d,*a); v[e].append(t); rss[e]=max(rss[e],m); out[e]=o; code[e]=c
    b,c=statistics.median(v["base"]),statistics.median(v["new"])
    RESULTS.append(dict(run=label,base_seconds=b,candidate_seconds=c,ratio=c/b,base_samples=v["base"],candidate_samples=v["new"],same_output=out["base"]==out["new"],base_exit=code["base"],candidate_exit=code["new"],passes=c/b<=1.5))
    if output := os.environ.get("TQ_BENCH_OUTPUT"):
        Path(output).write_text(json.dumps(RESULTS,indent=2)+"\n")
    print(f"{label}: base {b:.2f}s new {c:.2f}s ratio {c/b:.2f} | rss base {rss['base']:.0f}MB new {rss['new']:.0f}MB | exit {code['base']}/{code['new']} same-output {out['base']==out['new']} | samples base {[round(x,2) for x in v['base']]} new {[round(x,2) for x in v['new']]}",flush=True)
def body(i,k,pkg="p"): return f"package {pkg}\nimport org.junit.Test\nimport org.junit.Assert.assertEquals\nclass T{i} {{\n@Test fun a() {{ assertEquals(37, f({k})) }}\n\n\n\n@Test fun b() {{ assertEquals(41, g({i})) }}\n}}\n"
MATCH="package p\nimport io.kotest.matchers.shouldBe\nimport org.junit.Test\nclass M {{ @Test fun a() {{ f() shouldBe 3 }} }}\n".format()
import atexit
W=Path(tempfile.mkdtemp(prefix="tq-jvm-bench-"))
atexit.register(shutil.rmtree, W, ignore_errors=True)
def fresh(name):
    d=W/name; shutil.rmtree(d,ignore_errors=True); d.mkdir(parents=True); git(d,"init","-q"); return d
def flat(d,n,matcher=False):
    q=d/"src/test/kotlin/p"; q.mkdir(parents=True); (d/"build.gradle.kts").write_text("\n")
    for i in range(n): (q/f"T{i}.kt").write_text(body(i,i))
    if matcher: (q/"M.kt").write_text(MATCH)
    git(d,"add","-A"); git(d,"commit","-qm","x"); return q
DEEP="app/src/test/java/com/acme/product/feature/area/sub"
def deep(d,n):
    (d/"settings.gradle.kts").write_text("\n"); (d/"app").mkdir(); (d/"app/build.gradle.kts").write_text("\n")
    for i in range(n):
        q=d/DEEP/f"pkg{i//50}"; q.mkdir(parents=True,exist_ok=True); (q/f"T{i}.kt").write_text(body(i,i,f"com.acme.product.feature.area.sub.pkg{i//50}"))
def scen_deep():
    d=fresh("deep"); deep(d,2000); git(d,"add","-A"); git(d,"commit","-qm","x")
    both("deep paths, 2000 plain JUnit, lint .",d,"lint",".","--json",n=3)
    both("deep paths, 2000 plain JUnit, lint one package dir (50 files)",d,"lint",DEEP+"/pkg0","--json",n=3)
    both("deep paths, 2000 plain JUnit, lint one file",d,"lint",DEEP+"/pkg0/T1.kt","--json",n=3)
def scen_mono(total=150000):
    d=fresh("mono"); deep(d,300)
    for i in range(total//100):
        q=d/f"web/packages/pkg{i//100}/mod{i}"; q.mkdir(parents=True)
        for j in range(100): (q/f"f{j}.json").write_text("{}\n")
    git(d,"add","-A"); git(d,"commit","-qm","x")
    both(f"monorepo, 300 plain JUnit + {total} other tracked files, lint .",d,"lint",".","--json",n=3)
    both(f"monorepo, 300 plain JUnit + {total} other tracked files, lint app",d,"lint","app","--json",n=3)
    both(f"monorepo, 300 plain JUnit + {total} other tracked files, lint one file",d,"lint",DEEP+"/pkg0/T1.kt","--json",n=3)
    for i in range(20): (d/DEEP/f"pkg0/T{i}.kt").write_text(body(i,i+5000,"com.acme.product.feature.area.sub.pkg0"))
    both(f"monorepo, since HEAD, 20 edited uncommitted",d,"lint","--since","HEAD","--json",n=3)
def scen_mixed(n):
    d=fresh(f"mixed{n}"); q=flat(d,n,matcher=True)
    both(f"mixed, {n} JUnit + one matcher file, lint .",d,"lint",".","--json",n=3)
    both(f"mixed, {n} JUnit + one matcher file, lint one file",d,"lint","src/test/kotlin/p/T1.kt","--json",n=3)
    for i in range(20): (q/f"T{i}.kt").write_text(body(i,i+5000))
    both(f"mixed, {n} JUnit + one matcher file, since HEAD, 20 edited uncommitted",d,"lint","--since","HEAD","--json",n=3)
    git(d,"add","-A"); git(d,"commit","-qm","edit")
    both(f"mixed, {n} JUnit + one matcher file, since HEAD~1, 20 edited in one commit",d,"lint","--since","HEAD~1","--json",n=3)
    for c in range(20):
        (q/f"T{c}.kt").write_text(body(c,c+9000)); git(d,"add","-A"); git(d,"commit","-qm",f"e{c}")
    both(f"mixed, {n} JUnit + one matcher file, since HEAD~20, 1 edited per commit",d,"lint","--since","HEAD~20","--json",n=3)
def scen_plain(n):
    d=fresh(f"plain{n}"); q=flat(d,n)
    both(f"plain, {n} JUnit, lint .",d,"lint",".","--json",n=3)
    both(f"plain, {n} JUnit, lint one file",d,"lint","src/test/kotlin/p/T1.kt","--json",n=3)
    for c in range(20):
        (q/f"T{c}.kt").write_text(body(c,c+9000)); git(d,"add","-A"); git(d,"commit","-qm",f"e{c}")
    both(f"plain, {n} JUnit, since HEAD~20, 1 edited per commit",d,"lint","--since","HEAD~20","--json",n=3)
def scen_modules(m,per=4,edits=100):
    d=fresh(f"modules{m}"); (d/"settings.gradle.kts").write_text("\n"); paths=[]
    for k in range(m):
        q=d/f"features/f{k}/src/test/kotlin/com/acme/f{k}"; q.mkdir(parents=True); (d/f"features/f{k}/build.gradle.kts").write_text("\n")
        for j in range(per):
            i=k*per+j; (q/f"T{i}.kt").write_text(body(i,i,f"com.acme.f{k}")); paths.append((q/f"T{i}.kt",i,f"com.acme.f{k}"))
    git(d,"add","-A"); git(d,"commit","-qm","x")
    both(f"{m} modules x {per} plain JUnit, lint .",d,"lint",".","--json",n=3)
    step=max(1,len(paths)//edits)
    for path,i,pkg in paths[::step][:edits]: path.write_text(body(i,i+5000,pkg))
    both(f"{m} modules x {per} plain JUnit, since HEAD, {edits} edited uncommitted",d,"lint","--since","HEAD","--json",n=3)
    git(d,"add","-A"); git(d,"commit","-qm","edit")
    both(f"{m} modules x {per} plain JUnit, since HEAD~1, {edits} edited in one commit",d,"lint","--since","HEAD~1","--json",n=3)
def scen_real(project,*cmds):
    d=H/"corpus"/project
    for label,a,n in cmds: both(f"{project}, {label}",d,*a,"--json",n=n)
if __name__=="__main__":
    for s in sys.argv[1:]:
        if s=="deep": scen_deep()
        elif s=="mono": scen_mono()
        elif s.startswith("mixed"): scen_mixed(int(s[5:]))
        elif s.startswith("plain"): scen_plain(int(s[5:]))
        elif s.startswith("modules"): scen_modules(int(s[7:]))
        elif s=="notificapp":
            f=git(H/"corpus/notificapp","ls-files","*Test.kt").splitlines()[0]
            scen_real("notificapp",("lint .",["lint","."],3),(f"lint one file ({f})",["lint",f],5),("since HEAD~5",["lint","--since","HEAD~5"],3),("since HEAD~30",["lint","--since","HEAD~30"],1))
        elif s=="arrow":
            f=[x for x in git(H/"corpus/arrow","ls-files","*Test.kt").splitlines()][0]
            scen_real("arrow",("lint .",["lint","."],3),(f"lint one file ({f})",["lint",f],5))
        elif s=="fauxx":
            f=git(H/"corpus/fauxx","ls-files","*Test.kt").splitlines()[0]
            scen_real("fauxx",("lint .",["lint","."],3),(f"lint one file ({f})",["lint",f],5))
        elif s=="spring":
            f=git(H/"corpus/spring","ls-files","spring-core/src/test/java/*Tests.java").splitlines()[0]
            scen_real("spring",("lint spring-core",["lint","spring-core"],3),(f"lint one file ({f})",["lint",f],5))
        elif s in ("kotest","okhttp","detekt","AntennaPod","compose-samples"):
            scen_real(s,("lint .",["lint","."],3 if s!="okhttp" else 1))
