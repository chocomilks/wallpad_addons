"""정답을 아는 가상 집. 학습 모델과 일부러 다르게: 3층(공기·바닥·벽), 창문 열기, 사람 열, 밸브 지연."""
import numpy as np

from app.model import DAY, sun_basis
LAT,LON=37.5,127.0
T0=1797865200  # 2026-12-22 KST 0시
def weather(days,seed=0,cold=-3):
    g=np.random.default_rng(seed);n=days*DAY;ts=T0+np.arange(n)*300
    h=(ts+32400)%86400/3600
    base=np.interp(np.arange(n)/DAY,np.arange(days+1),cold+np.cumsum(g.normal(0,2.2,days+1))*0.6+g.normal(0,2,days+1))
    to=base+4*np.cos((h-15)/24*2*np.pi)
    cl=np.clip(np.interp(np.arange(n)/72,np.arange(days*4+1),g.beta(.6,.6,days*4+1)),0,1)
    return ts,to,cl
class House:
    def __init__(s,k,seed=0):
        # (C 단위 Wh/m2K) 공기+가구 cA, 바닥 cF, 벽 cW
        g=np.random.default_rng(seed+k*7)
        s.cA=18*g.uniform(.8,1.3);s.cF=38*g.uniform(.8,1.3);s.cW=90*g.uniform(.8,1.3)
        s.hF=8.5*g.uniform(.85,1.1);s.hW=5*g.uniform(.8,1.2);s.ua=[.6,.62,.75,.65][k]*g.uniform(.9,1.1);s.uw=.35
        s.Q=[95,90,85,100][k]*g.uniform(.9,1.1);s.sun=np.array([[28,20],[10,4],[4,10],[20,5]][k]);s.gain=2.5;s.g=g;s.nb=[1.,2.8,1.,1.][k]
    def run(s,ts,to,cl,ctl,seed=0,x=(23.,24.,22.)):
        g=np.random.default_rng(seed);sb=sun_basis(ts,LAT,LON,cl)
        n=len(ts);A,F,W=x;v=0.;rd=[];U=np.zeros(n);T=np.zeros(n);R=np.zeros(n)
        h=(ts+32400)%86400/3600
        win=np.zeros(n)
        for d in range(n//DAY):
            if g.random()<.5:
                i=d*DAY+int(g.uniform(8,20)*12);win[i:i+g.integers(2,5)]=1
        occ=np.convolve(g.normal(0,1,n),np.ones(36)/6,'same')*.8
        cmd=0
        for i in range(n):
            acc=0;uu=0
            for m in range(5):
                r=np.floor(A+.5+g.normal(0,.03));acc+=r
                cmd=ctl(i*5+m,r)
                v+=(cmd-v)*.35; uu+=cmd
                qs=s.hF*(F-A);qw=s.hW*(W-A)
                A+=(qs+qw+s.ua*(1+6*win[i])*(to[i]-A)+s.sun@sb[i]+s.gain*(1+.5*occ[i])+s.nb*(23.3-A))/s.cA/60
                F+=(s.Q*v-qs-.25*(F-20))/s.cF/60;W+=(-qw+s.uw*(to[i]-W))/s.cW/60
            U[i]=uu/5;T[i]=A;R[i]=acc/5
        return R,U,T
def v2(target,run,rest):
    st={'on':False,'t':-9999}
    def c(m,r):
        d=m-st['t']
        if not st['on'] and d>=run+rest and r<target: st.update(on=True,t=m)
        elif st['on'] and (d>=run or (r>=target and d>=10)): st['on']=False
        return 1. if st['on'] and r<target else 0.
    return c
