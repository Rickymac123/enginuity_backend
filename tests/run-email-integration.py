"""Real browser, production Next API, disposable FastAPI signup DB and protected report."""
from pathlib import Path
import os,sys,subprocess,tempfile,shutil,time,urllib.request,urllib.error,json,hashlib
backend,frontend=map(Path,sys.argv[1:3]);fixtures=Path(__file__).parent
node=Path('/opt/command-centre-pete/node-path').read_text().strip()
python='/var/lib/command-centre-pete/dependencies/contract-pros-backend/venv/bin/python'
with tempfile.TemporaryDirectory(prefix='cp-email-integrated-') as temp:
    work=Path(temp);back=work/'backend';front=work/'frontend';processes=[]
    for source,target in [(backend,back),(frontend,front)]:
        shutil.copytree(source,target,ignore=shutil.ignore_patterns('.git','node_modules','.next','venv','__pycache__','.pytest_cache','*.sqlite','*.db','.env*'))
    shutil.copytree('/var/lib/command-centre-pete/dependencies/contract-pros-frontend/node_modules',front/'node_modules',symlinks=True)
    env=dict(os.environ,HOME='/tmp',PYTHONDONTWRITEBYTECODE='1',DATABASE_URL='sqlite:///'+str(work/'isolated.sqlite'),SECRET='synthetic-integration-secret-only',MIA_SIGNUP_METRICS_TOKEN='synthetic-integration-metrics-'+'x'*40,NEXT_PUBLIC_API_URL='http://127.0.0.1:38888',NEXT_PUBLIC_API_BASE_URL='http://127.0.0.1:38888',BACKEND_URL='http://127.0.0.1:38888',NEXT_TELEMETRY_DISABLED='1',NODE_OPTIONS='--max-old-space-size=2048 --v8-pool-size=2',RAYON_NUM_THREADS='2',UV_THREADPOOL_SIZE='2',CIRCLE_NODE_TOTAL='2',NODE_PATH='/opt/command-centre-pete/browser-runtime/node_modules',PLAYWRIGHT_BROWSERS_PATH='/opt/command-centre-pete/browser-runtime/browsers')
    def start(command,cwd,log):
        handle=log.open('w');p=subprocess.Popen(command,cwd=cwd,env=env,stdout=handle,stderr=subprocess.STDOUT);processes.append((p,handle));return p
    def ready(url,p):
        deadline=time.monotonic()+35
        while time.monotonic()<deadline:
            if p.poll() is not None: raise RuntimeError('Test server exited early')
            try:
                urllib.request.urlopen(url,timeout=1).close();return
            except urllib.error.HTTPError as error:
                if error.code in (401,404): return
            except OSError: pass
            time.sleep(.2)
        raise RuntimeError('Loopback fixture did not become ready')
    try:
        env['PYTHONPATH']=str(back)
        backend_process=start([python,str(fixtures/'email-backend-fixture.py')],back,work/'backend.log')
        ready('http://127.0.0.1:38888/internal/marketing/signups',backend_process)
        build=subprocess.run([node,str(front/'node_modules/next/dist/bin/next'),'build','--webpack'],cwd=front,env=env,capture_output=True,text=True,timeout=115)
        if build.returncode: print(build.stdout[-2000:],build.stderr[-2000:]);raise RuntimeError('Production frontend build failed')
        print('PASS production frontend build for real API integration',flush=True)
        frontend_process=start([node,str(front/'node_modules/next/dist/bin/next'),'start','--hostname','127.0.0.1','--port','38765'],front,work/'frontend.log')
        ready('http://127.0.0.1:38765/',frontend_process)
        result=subprocess.run([node,str(fixtures/'email-integration.cjs')],cwd=front,env=env,capture_output=True,text=True,timeout=100)
        print(result.stdout,result.stderr,flush=True)
        assert result.returncode==0,'Real integrated browser signup failed'
    except BaseException:
        for file in [work/'backend.log',work/'frontend.log']:
            if file.exists(): print(file.name,file.read_text()[-2500:],flush=True)
        raise
    finally:
        for process,handle in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
            handle.close()
