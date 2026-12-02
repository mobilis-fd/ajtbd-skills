# Synthetic check of EQ06-M statistical method (no real data). Seeds fixed.
import numpy as np, json, sys
rng=np.random.default_rng(20261202)
N=6; T=int(sys.argv[1]) if len(sys.argv)>1 else 188; SIMS=int(sys.argv[2]) if len(sys.argv)>2 else 600; B=399; BLOCK=6
def simulate(ic_target,rho,phi,ar,volclust):
    # residual (excess vs benchmark) returns with equicorrelation rho, vol clustering regimes, AR(ar) in time
    C=np.full((N,N),rho)+np.eye(N)*(1-rho); L=np.linalg.cholesky(C)
    s=np.zeros((T+1,N)); s[0]=rng.standard_normal(N)
    for t in range(1,T+1): s[t]=phi*s[t-1]+np.sqrt(1-phi**2)*rng.standard_normal(N)
    z=(s-s.mean(1,keepdims=True))/s.std(1,keepdims=True)
    vol=np.where(rng.random(T)<volclust,2.0,1.0) if volclust>0 else np.ones(T)
    # make regimes persistent
    if volclust>0:
        reg=np.zeros(T); st=0
        for t in range(T):
            if rng.random()<0.08: st=1-st
            reg[t]=st
        vol=np.where(reg==1,2.0,1.0)
    e=(rng.standard_normal((T,N))@L.T)*vol[:,None]
    for t in range(1,T): e[t]+=ar*e[t-1]
    # signal effect: r_{t} (t=1..T) = lam*z_{t-1} + e ; lam chosen so that population IC approx ic_target
    lam=ic_target*np.sqrt(1-rho)*1.0/np.sqrt(max(1e-9,1-ic_target**2))
    r=lam*z[:-1]*vol[:,None]+e
    return z[:-1],r
def rank(a): return a.argsort(1).argsort(1).astype(float)
def ic_series(z,r):
    rz=rank(z); rr=rank(r); rz-=rz.mean(1,keepdims=True); rr-=rr.mean(1,keepdims=True)
    return (rz*rr).sum(1)/np.sqrt((rz**2).sum(1)*(rr**2).sum(1))
def port_series(z,r):
    top=np.argsort(-z,1)[:,:2]; lo=np.take_along_axis(r,top,1).mean(1)  # long-only top-2 ($50 each)
    return lo-r.mean(1)  # minus equal-weight control
idx_cache={}
def cbb_t(x):
    n=len(x); m=x.mean(); se=x.std(ddof=1)/np.sqrt(n)
    if n not in idx_cache:
        nb=int(np.ceil(n/BLOCK)); st=rng.integers(0,n,(B,nb))
        idx=(st[:,:,None]+np.arange(BLOCK)[None,None,:]).reshape(B,-1)[:,:n]%n; idx_cache[n]=idx
    xb=x[idx_cache[n]]; mb=xb.mean(1); sb=xb.std(1,ddof=1)/np.sqrt(n)
    tb=(mb-m)/sb; t0=m/se
    return np.mean(np.abs(tb)>=abs(t0))
def nw_t(x,L=6):
    n=len(x); u=x-x.mean(); g=[u[k:]@u[:n-k]/n for k in range(L+1)]
    v=g[0]+2*sum((1-k/(L+1))*g[k] for k in range(1,L+1))
    from math import erf,sqrt
    t=x.mean()/np.sqrt(v/n); p=2*(1-0.5*(1+erf(abs(t)/sqrt(2)))); return p
def run(ic,rho,phi,ar,vc):
    rej={'ic_cbb':0,'ic_nw':0,'port_cbb':0,'port_nw':0}; ics=[]; ps=[]
    for _ in range(SIMS):
        z,r=simulate(ic,rho,phi,ar,vc)
        a=ic_series(z,r); p=port_series(z,r); ics.append(a.mean()); ps.append(p.mean())
        rej['ic_cbb']+=cbb_t(a)<0.05; rej['ic_nw']+=nw_t(a)<0.05
        rej['port_cbb']+=cbb_t(p)<0.05; rej['port_nw']+=nw_t(p)<0.05
    d={k:round(float(v)/SIMS,3) for k,v in rej.items()}; d['mean_realized_ic']=round(float(np.mean(ics)),3); d['mean_port_excess_in_resid_sd']=round(float(np.mean(ps)),3); return d
out=[]
for rho in (0.3,0.6):
  for phi in (0.0,0.8):
    for (ar,vc) in ((0.0,0),(0.1,1)):
      for ic in (0.0,0.05,0.10,0.15):
        res=run(ic,rho,phi,ar,vc); row=dict(T=T,rho=rho,signal_ar=phi,return_ar=ar,vol_regimes=bool(vc),true_ic=ic,**res); out.append(row); print(row,flush=True)
json.dump(out,open(f'/tmp/claude-0/eq06/synth_power_T{T}.json','w'),indent=1)
