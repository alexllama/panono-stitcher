#!/usr/bin/env python3
"""Panono UPF -> equirectangular 360 stitch, v4.

v4 changes vs v3:
  * Seam-selection blending mode (--blend seam) to eliminate ghosting on
    near objects (parallax). Picks the best camera per pixel and feathers
    only a narrow transition near seams. Default is 'seam'.
  * Multi-band mode (--blend multiband) kept as option.
  * Memory-safe: never holds all 36 linear RGB camera frames at once.
  * Mild unsharp + exposure/tone controls retained.

Usage: python3 stitch.py INPUT.upf OUTPUT_DIR [options]
"""
import sys, os, json, zipfile, math, subprocess, argparse
import numpy as np

HALF_W, HALF_H = 1032, 776
FW, FH = 2*HALF_W, 2*HALF_H

def load_planes(z, cam):
    out=[]
    for name in cam['imageFilenames']:
        data=z.read(name)
        p=subprocess.run(['ffmpeg','-v','error','-i','pipe:0','-f','rawvideo','-pix_fmt','gray','pipe:1'],
                         input=data,stdout=subprocess.PIPE)
        if p.returncode!=0: raise RuntimeError('ffmpeg failed: '+name)
        a=np.frombuffer(p.stdout,dtype=np.uint8)
        if a.size!=HALF_W*HALF_H: raise RuntimeError(f'unexpected plane size {a.size} for {name}')
        out.append(a.astype(np.float32).reshape(HALF_H,HALF_W))
    return out

def vign_table(z):
    lines=z.read('vignetting_coeffs.txt').decode('utf-8',errors='ignore').strip().splitlines()
    return np.array([[float(x) for x in ln.split()] for ln in lines[1:]],dtype=np.float32)

def vign_maps(table, vscale, vpower):
    if vpower==0: return None
    yy,xx=np.mgrid[0:HALF_H,0:HALF_W].astype(np.float32)
    r=np.sqrt((xx-(HALF_W-1)/2)**2+(yy-(HALF_H-1)/2)**2)/math.hypot((HALF_W-1)/2,(HALF_H-1)/2)
    idx=np.clip(r*vscale*(len(table)-1),0,len(table)-1)
    i0=np.floor(idx).astype(np.int32); i1=np.minimum(i0+1,len(table)-1)
    f=idx-i0
    return [((1-f)*table[i0,c]+f*table[i1,c])**vpower for c in range(3)]

def upsample_phase(plane,px,py):
    h,w=plane.shape
    pad=np.pad(plane,1,mode='edge')
    def sh(dy,dx): return pad[1+dy:1+dy+h,1+dx:1+dx+w]
    out=np.empty((2*h,2*w),np.float32)
    qx,qy=1-px,1-py
    out[py::2,px::2]=plane
    out[py::2,qx::2]=0.5*(sh(0,-1)+sh(0,1))
    out[qy::2,px::2]=0.5*(sh(-1,0)+sh(1,0))
    out[qy::2,qx::2]=0.25*(sh(-1,-1)+sh(-1,1)+sh(1,-1)+sh(1,1))
    return out

def camera_linear(p4, cam, black, vig, exposure, gorder='G0G1', phase=(0,0)):
    R,G0,G1,B=[np.clip(p-black,0,None)/255.0 for p in p4]
    if vig is not None:
        R*=vig[0]; G0*=vig[1]; G1*=vig[1]; B*=vig[2]
    a,b=(G0,G1) if gorder=='G0G1' else (G1,G0)
    mp={'R':R,'Ga':a,'Gb':b,'B':B}
    pat=[['R','Ga'],['Gb','B']]
    bpx,bpy=phase
    rgb=np.empty((FH,FW,3),np.float32)
    for dr in range(2):
        for dc in range(2):
            k=pat[dr][dc]
            rgb[:,:,{'R':0,'G':1,'B':2}[k[0]]]=upsample_phase(mp[k],(bpx+dc)%2,(bpy+dr)%2)
    wb=np.array(cam.get('whiteBalance',[1,1,1]),dtype=np.float32)
    cm=np.array(cam.get('colorMatrix',np.eye(3,dtype=np.float32)),dtype=np.float32)
    rs=cm.sum(axis=1,keepdims=True)
    cm=cm/np.where(np.abs(rs)>1e-6,rs,1.0)
    return np.tensordot(rgb*wb[None,None,:]*exposure,cm.T,axes=1)

def tone_map(x, strength=1.0, mode='reinhard', gamma=2.2):
    x=np.clip(x,0,None)*strength
    if mode=='reinhard': y=x/(1.0+x)
    elif mode=='filmic': y=1.0-np.exp(-x)
    elif mode=='aces': y=np.clip((x*(2.51*x+0.03))/(x*(2.43*x+0.59)+0.14),0,1)
    else: raise ValueError(mode)
    return np.power(y,1.0/gamma)

def write_jpg(arr_u8,path):
    h,w=arr_u8.shape[:2]
    p=subprocess.run(['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','rgb24','-s',f'{w}x{h}',
                      '-i','pipe:0','-q:v','2',path],input=arr_u8.tobytes())
    if p.returncode!=0: raise RuntimeError('ffmpeg write failed: '+path)

def blur_box(x,k):
    if k<=1: return x
    lo,hi=k//2,k-k//2
    other=((0,0),)*(x.ndim-2)
    for _ in range(3):
        cs=np.cumsum(np.pad(x,((0,0),(lo,hi))+other,mode='edge'),axis=1)
        x=(cs[:,k:]-cs[:,:-k])/k
        cs=np.cumsum(np.pad(x,((lo,hi),(0,0))+other,mode='edge'),axis=0)
        x=(cs[k:]-cs[:-k])/k
    return x

def down2(x):
    # trim odd edge so 2x2 blocks align
    h, w = x.shape[:2]
    h2, w2 = h - (h % 2), w - (w % 2)
    x = x[:h2, :w2]
    return 0.25 * (x[0::2, 0::2] + x[1::2, 0::2] + x[0::2, 1::2] + x[1::2, 1::2])

def up2(x, out_hw=None):
    h, w = x.shape[:2]
    oh, ow = (2*h, 2*w) if out_hw is None else out_hw
    o = np.empty((2*h, 2*w) + x.shape[2:], np.float32)
    o[0::2, 0::2] = x; o[0::2, 1::2] = x; o[1::2, 0::2] = x; o[1::2, 1::2] = x
    o = blur_box(o, 2)
    if o.shape[0] != oh or o.shape[1] != ow:
        # pad/crop to exact target size (handles odd pyramid dimensions)
        ohh, oww = o.shape[:2]
        if ohh >= oh and oww >= ow:
            o = o[:oh, :ow]
        else:
            pad_h = max(0, oh - ohh)
            pad_w = max(0, ow - oww)
            o = np.pad(o, ((0, pad_h), (0, pad_w)) + ((0, 0),) * (o.ndim - 2), mode='edge')
            o = o[:oh, :ow]
    return o
def gauss_pyramid(x,levels):
    pyr=[]; cur=x
    for l in range(levels):
        pyr.append(blur_box(cur,2 if l==0 else 3)); cur=down2(pyr[-1])
    return pyr

def fold_angle(k, k2):
    if k>=0 and k2>=0: return math.pi/2
    if abs(k2)<1e-9:
        t=-1.0/k if k<0 else None
    else:
        D=k*k-4*k2
        if D<0: return math.pi/2
        s=math.sqrt(D)
        roots=[(-k-s)/(2*k2),(-k+s)/(2*k2)]
        pos=[r for r in roots if r>0]
        t=min(pos) if pos else None
    return math.atan(math.sqrt(t)) if t and t>0 else math.pi/2



def _cam_geom(cam,k,k2,outW,outH,projection='equirect',yaw=0,pitch=0,roll=0,fov=100,max_lat=90):
    R=np.array(cam['rotationMatrix'],dtype=np.float64)
    K=np.array(cam['intrinsicMatrix'],dtype=np.float64)
    fx,fy,cx,cy=K[0,0],K[1,1],K[0,2],K[1,2]
    rect_angle=math.atan2(math.hypot(cx,cy),fx)
    max_angle=min(fold_angle(k,k2),rect_angle+math.radians(15))+math.radians(2)
    fwd=R.T@np.array([0,0,1.0]); fwd/=np.linalg.norm(fwd)
    latc=math.asin(np.clip(fwd[1],-1,1)); lonc=math.atan2(fwd[0],fwd[2])
    lons=(np.arange(outW)+0.5)/outW*2*math.pi-math.pi
    if projection=='equirect':
        lim=min(math.radians(max_lat),math.pi/2)
        y0=max(0,int((0.5-(min(latc+max_angle,lim))/math.pi)*outH))
        y1=min(outH,int((0.5-(max(latc-max_angle,-lim))/math.pi)*outH)+1)
        aa=((lonc-max_angle+math.pi)%(2*math.pi))-math.pi
        bb=((lonc+max_angle+math.pi)%(2*math.pi))-math.pi
        xs=np.where((lons>=aa)&(lons<=bb) if aa<=bb else (lons>=aa)|(lons<=bb))[0]
        view=None
    else:
        y0,y1=0,outH
        xs=np.arange(outW)
        yawr,pitchr,rollr,fovr=map(math.radians,[yaw,pitch,roll,fov])
        cyaw,syaw=math.cos(yawr),math.sin(yawr); cp,sp=math.cos(pitchr),math.sin(pitchr); cr,sr=math.cos(rollr),math.sin(rollr)
        Ry=np.array([[cyaw,0,syaw],[0,1,0],[-syaw,0,cyaw]]); Rx=np.array([[1,0,0],[0,cp,-sp],[0,sp,cp]]); Rz=np.array([[cr,-sr,0],[sr,cr,0],[0,0,1]])
        Rview=Ry@Rx@Rz
        fpx=(outW/2)/math.tan(fovr/2)
        view=(Rview,fpx,(outW-1)/2,(outH-1)/2)
    return R,fx,fy,cx,cy,y0,y1,lons,xs,view,projection

def _row_dirs(y,xs,lons,projection,view):
    if projection=='equirect':
        lat=(0.5-(y+0.5)/len_or_one)*math.pi
    return None

def _row_world(y,xs,lons,projection,view,outH):
    if projection=='equirect':
        lat=(0.5-(y+0.5)/outH)*math.pi
        cl=math.cos(lat); sl=math.sin(lat); lon=lons[xs]
        return np.stack([cl*np.sin(lon),np.full_like(lon,sl),cl*np.cos(lon)],axis=-1)
    Rview,fpx,cxp,cyp=view
    yy=y-cyp; xx=xs-cxp
    d=np.stack([xx,np.full_like(xx,yy,dtype=np.float64),np.full_like(xx,fpx,dtype=np.float64)],axis=-1)
    n=np.linalg.norm(d,axis=1,keepdims=True); d=d/np.maximum(n,1e-9)
    d[:,1]*=-1
    return (Rview@d.T).T

def project_camera(img, cam, k, k2, outW, outH, feather_power=1.5, projection='equirect', yaw=0,pitch=0,roll=0,fov=100,max_lat=90):
    I=np.zeros((outH,outW,3),np.float32)
    W=np.zeros((outH,outW),np.float32)
    R,fx,fy,cx,cy,y0,y1,lons,xs,view,projection=_cam_geom(cam,k,k2,outW,outH,projection,yaw,pitch,roll,fov,max_lat)
    if len(xs)==0 or y1<=y0: return I,W
    corner_r=math.hypot(cx,cy)
    for y in range(y0,y1):
        dw=_row_world(y,xs,lons,projection,view,outH)
        dc=(R@dw.T).T
        zc=dc[:,2]
        idx=np.where(zc>0.1)[0]
        if len(idx)==0: continue
        xn=dc[idx,0]/zc[idx]; yn=dc[idx,1]/zc[idx]
        r2=xn*xn+yn*yn
        fd=1.0+k*r2+k2*r2*r2
        ok=fd>0.05
        idx=idx[ok]; xn=xn[ok]; yn=yn[ok]; fd=fd[ok]
        if len(idx)==0: continue
        u=fx*xn*fd+cx; v=fy*yn*fd+cy
        ok2=(u>=1)&(u<FW-2)&(v>=1)&(v<FH-2)
        idx=idx[ok2]; u=u[ok2]; v=v[ok2]
        if len(idx)==0: continue
        x0=np.floor(u).astype(np.int32); y0i=np.floor(v).astype(np.int32)
        wx=(u-x0)[:,None]; wy=(v-y0i)[:,None]
        px=(1-wy)*((1-wx)*img[y0i,x0]+wx*img[y0i,x0+1])+wy*((1-wx)*img[y0i+1,x0]+wx*img[y0i+1,x0+1])
        rad=np.sqrt((u-cx)**2+(v-cy)**2)/corner_r
        ww=(np.clip(1.0-rad,0,1)**feather_power*np.clip(zc[idx],0,1)**0.5)[:,None]
        I[y,xs[idx]]=px
        W[y,xs[idx]]=ww[:,0]
    return I,W

def project_weights_only(cam, k, k2, outW, outH, feather_power=1.5, projection='equirect', yaw=0,pitch=0,roll=0,fov=100,max_lat=90):
    W=np.zeros((outH,outW),np.float32)
    R,fx,fy,cx,cy,y0,y1,lons,xs,view,projection=_cam_geom(cam,k,k2,outW,outH,projection,yaw,pitch,roll,fov,max_lat)
    if len(xs)==0 or y1<=y0: return W
    corner_r=math.hypot(cx,cy)
    for y in range(y0,y1):
        dw=_row_world(y,xs,lons,projection,view,outH)
        dc=(R@dw.T).T
        zc=dc[:,2]
        idx=np.where(zc>0.1)[0]
        if len(idx)==0: continue
        xn=dc[idx,0]/zc[idx]; yn=dc[idx,1]/zc[idx]
        r2=xn*xn+yn*yn
        fd=1.0+k*r2+k2*r2*r2
        ok=fd>0.05
        idx=idx[ok]; xn=xn[ok]; yn=yn[ok]; fd=fd[ok]; zc2=zc[idx]
        if len(idx)==0: continue
        u=fx*xn*fd+cx; v=fy*yn*fd+cy
        ok2=(u>=1)&(u<FW-2)&(v>=1)&(v<FH-2)
        idx=idx[ok2]; u=u[ok2]; v=v[ok2]; zc2=zc2[ok2]
        if len(idx)==0: continue
        rad=np.sqrt((u-cx)**2+(v-cy)**2)/corner_r
        W[y,xs[idx]]=(np.clip(1.0-rad,0,1)**feather_power*np.clip(zc2,0,1)**0.5).astype(np.float32)
    return W

def merge_seam(cams, z, black, vig, exposure, bayer, phase, k, k2, outW, outH, feather, seam_width,
               projection='equirect', yaw=0, pitch=0, roll=0, fov=100, max_lat=90):
    """Ghost-free seam blend: pick best camera per pixel, feather only near seams.

    Memory-safe: holds only owner/runner maps + 2 RGB buffers + 1 camera at a time.
    """
    # Pass 1: owner and runner-up by projection weight (geometry only)
    best_w=np.zeros((outH,outW),np.float32)
    best_id=np.full((outH,outW),-1,np.int16)
    second_w=np.zeros((outH,outW),np.float32)
    second_id=np.full((outH,outW),-1,np.int16)
    for ci,cam in enumerate(cams):
        W=project_weights_only(cam,k,k2,outW,outH,feather,projection,yaw,pitch,roll,fov,max_lat)
        take=W>best_w
        second_w=np.where(take,best_w,second_w)
        second_id=np.where(take,best_id,second_id)
        best_w=np.where(take,W,best_w)
        best_id=np.where(take,ci,best_id)
        mid=(~take)&(W>second_w)
        second_w=np.where(mid,W,second_w)
        second_id=np.where(mid,ci,second_id)
        if ci%6==0: print(f'  seam pass1 cam {ci+1}/{len(cams)}',flush=True)
        del W

    # blend weight for runner-up: nonzero only in narrow seam band
    # t=1 at true seam (equal weights), t=0 outside band
    margin=max(seam_width,1e-6)
    denom=np.maximum(best_w,1e-6)
    # use relative gap: how much worse is second than best
    gap=(best_w-second_w)/denom
    # blend runner where gap is small (close contest) and runner exists
    runner_alpha=np.where((second_id>=0)&(gap<margin), 0.5*(1.0-gap/margin), 0.0).astype(np.float32)
    owner_alpha=(1.0-runner_alpha).astype(np.float32)
    # ensure uncovered/solo pixels go to owner fully
    owner_alpha=np.where(best_id>=0,owner_alpha,0.0).astype(np.float32)
    runner_alpha=np.where(second_id>=0,runner_alpha,0.0).astype(np.float32)
    # normalize (handles solo-owner case)
    s=owner_alpha+runner_alpha
    m=s>1e-6
    owner_alpha[m]/=s[m]; runner_alpha[m]/=s[m]

    # Pass 2: sample colors for owner and runner only
    out=np.zeros((outH,outW,3),np.float32)
    for ci,cam in enumerate(cams):
        need_owner=(best_id==ci)
        need_runner=(second_id==ci)
        if not (need_owner.any() or need_runner.any()):
            print(f'  seam pass2 cam {ci+1}/{len(cams)} skip',flush=True)
            continue
        img=camera_linear(load_planes(z,cam),cam,black,vig,exposure,bayer,phase)
        # project once (vectorized per row), then apply only where needed
        I,W=project_camera(img,cam,k,k2,outW,outH,feather,projection,yaw,pitch,roll,fov,max_lat)
        del img
        if need_owner.any():
            out[need_owner]+=I[need_owner]*owner_alpha[need_owner][:,None]
        if need_runner.any():
            out[need_runner]+=I[need_runner]*runner_alpha[need_runner][:,None]
        del I,W
        print(f'  seam pass2 cam {ci+1}/{len(cams)} done',flush=True)
    mask=best_id>=0
    return out, mask, best_id

def merge_multiband(cams, imgs_iter, k, k2, outW, outH, levels=4, feather=1.5):
    # legacy path expects preloaded imgs; keep for compatibility but prefer seam mode
    num=[np.zeros((max(1,outH>>l),max(1,outW>>l),3),np.float32) for l in range(levels)]
    den=[np.zeros((max(1,outH>>l),max(1,outW>>l)),np.float32) for l in range(levels)]
    maxw=np.zeros((outH,outW),np.float32)
    owner=np.full((outH,outW),-1,np.int16)
    for ci,(cam,img) in enumerate(zip(cams,imgs_iter)):
        I,W=project_camera(img,cam,k,k2,outW,outH,feather)
        better=W>maxw
        maxw[better]=W[better]; owner[better]=ci
        M=I*W[:,:,None]
        pM=gauss_pyramid(M,levels)
        pW=gauss_pyramid(W,levels)
        ratios=[pM[l]/np.maximum(pW[l][:,:,None],1e-6) for l in range(levels)]
        for l in range(levels):
            band=ratios[l] if l==levels-1 else ratios[l]-up2(ratios[l+1])
            num[l]+=pW[l][:,:,None]*band
            den[l]+=pW[l]
        if ci%9==0: print(f'  projected/blended camera {ci+1}/{len(cams)}',flush=True)
    out=np.zeros_like(num[0])
    for l in range(levels-1,-1,-1):
        band=num[l]/np.maximum(den[l][:,:,None],1e-6)
        out=band if l==levels-1 else up2(out)+band
    return out, den[0]>1e-6, owner

def seam_metric(rgb, owner, mask):
    gx=np.abs(rgb[:,1:,:].astype(np.float32)-rgb[:,:-1,:].astype(np.float32)).mean(axis=2)
    gy=np.abs(rgb[1:,:,:].astype(np.float32)-rgb[:-1,:,:].astype(np.float32)).mean(axis=2)
    grad=np.zeros(rgb.shape[:2],np.float32)
    grad[:,1:]+=gx; grad[:-1,:]+=gy
    bnd=(owner[:,1:]!=owner[:,:-1]); bnd2=(owner[1:,:]!=owner[:-1,:])
    b=np.zeros(rgb.shape[:2],bool)
    b[:,1:]|=bnd; b[:,:-1]|=bnd; b[1:,:]|=bnd2; b[:-1,:]|=bnd2
    b&=mask&(owner>=0)
    interior=mask&(owner>=0)&(~b)
    return dict(boundary=float(grad[b].mean()) if b.any() else 0.0,
                interior=float(grad[interior].mean()) if interior.any() else 0.0,
                ratio=float(grad[b].mean()/max(grad[interior].mean(),1e-6)) if b.any() and interior.any() else 0.0)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('upf'); ap.add_argument('outdir')
    ap.add_argument('--output',default='equirectangular.jpg',help='output filename inside outdir')
    ap.add_argument('--exposure',type=float,default=2.0)
    ap.add_argument('--tone',type=float,default=1.0)
    ap.add_argument('--k',type=float,default=-2.0)
    ap.add_argument('--k2',type=float,default=2.2)
    ap.add_argument('--vig-scale',type=float,default=0.6)
    ap.add_argument('--vig-power',type=float,default=0.25)
    ap.add_argument('--no-vignetting',action='store_true')
    ap.add_argument('--blend',default='seam',choices=['seam','multiband'])
    ap.add_argument('--seam-width',type=float,default=0.12,help='relative weight-gap band for seam feather (smaller=fewer ghosts, harder seam)')
    ap.add_argument('--projection',default='equirect',choices=['equirect','rectilinear'])
    ap.add_argument('--yaw',type=float,default=0.0,help='view yaw degrees (rectilinear)')
    ap.add_argument('--pitch',type=float,default=0.0,help='view pitch degrees (rectilinear)')
    ap.add_argument('--roll',type=float,default=0.0,help='view roll degrees (rectilinear)')
    ap.add_argument('--fov',type=float,default=100.0,help='horizontal FOV degrees (rectilinear)')
    ap.add_argument('--max-lat',type=float,default=90.0,help='max latitude degrees from horizon to render (equirect); lower reduces pole stretching')
    ap.add_argument('--width',type=int,default=4096)
    ap.add_argument('--height',type=int,default=0,help='output height (0=auto: width/2 for equirect)')
    ap.add_argument('--bayer',default='G0G1')
    ap.add_argument('--phase',default='0,0')
    ap.add_argument('--feather',type=float,default=1.5)
    ap.add_argument('--levels',type=int,default=4)
    ap.add_argument('--tone-mode',default='reinhard',choices=['reinhard','filmic','aces'])
    ap.add_argument('--gamma',type=float,default=2.2)
    ap.add_argument('--sharpen',type=float,default=0.35)
    ap.add_argument('--cam-jpgs',action='store_true')
    args=ap.parse_args()
    os.makedirs(args.outdir,exist_ok=True)
    bpx,bpy=[int(x) for x in args.phase.split(',')]
    outW=args.width
    if args.height>0:
        outH=args.height
    elif args.projection=='equirect':
        outH=max(2,int(round(outW*(min(args.max_lat,90.0)/180.0))))
    else:
        outH=outW*3//4
    z=zipfile.ZipFile(args.upf)
    cams=json.loads(z.read('manifest.json'))['imageSets'][0]['cameras']
    black=cams[0].get('blackLevel',64)
    vig=None if args.no_vignetting else vign_maps(vign_table(z),args.vig_scale,args.vig_power)

    if args.blend=='seam':
        # optional cam jpg export (one at a time)
        if args.cam_jpgs:
            for cam in cams:
                lin=camera_linear(load_planes(z,cam),cam,black,vig,args.exposure,args.bayer,(bpx,bpy))
                write_jpg((np.clip(tone_map(lin,args.tone,args.tone_mode,args.gamma),0,1)*255).astype(np.uint8),
                          os.path.join(args.outdir,f'cam{cam["id"]:02d}.jpg'))
                del lin
            print('cam jpgs done',flush=True)
        merged,mask,owner=merge_seam(cams,z,black,vig,args.exposure,args.bayer,(bpx,bpy),
                                     args.k,args.k2,outW,outH,args.feather,args.seam_width,
                                     args.projection,args.yaw,args.pitch,args.roll,args.fov,args.max_lat)
    else:
        # multiband: load one by one? original expected list; keep memory-safe by streaming
        # but multiband as implemented needs pyramids accumulated - we can stream
        # We'll build incrementally by loading per cam.
        num=[np.zeros((max(1,outH>>l),max(1,outW>>l),3),np.float32) for l in range(args.levels)]
        den=[np.zeros((max(1,outH>>l),max(1,outW>>l)),np.float32) for l in range(args.levels)]
        maxw=np.zeros((outH,outW),np.float32)
        owner=np.full((outH,outW),-1,np.int16)
        for ci,cam in enumerate(cams):
            img=camera_linear(load_planes(z,cam),cam,black,vig,args.exposure,args.bayer,(bpx,bpy))
            if args.cam_jpgs:
                write_jpg((np.clip(tone_map(img,args.tone,args.tone_mode,args.gamma),0,1)*255).astype(np.uint8),
                          os.path.join(args.outdir,f'cam{cam["id"]:02d}.jpg'))
            I,W=project_camera(img,cam,args.k,args.k2,outW,outH,args.feather)
            better=W>maxw; maxw[better]=W[better]; owner[better]=ci
            M=I*W[:,:,None]
            pM=gauss_pyramid(M,args.levels); pW=gauss_pyramid(W,args.levels)
            ratios=[pM[l]/np.maximum(pW[l][:,:,None],1e-6) for l in range(args.levels)]
            for l in range(args.levels):
                band = ratios[l] if l == args.levels-1 else ratios[l] - up2(ratios[l+1], ratios[l].shape[:2])
                num[l] += pW[l][:,:,None] * band
                den[l] += pW[l]
            del img,I,W,M,pM,pW,ratios
            if ci%9==0: print(f'  multiband cam {ci+1}/{len(cams)}',flush=True)
        out = np.zeros_like(num[0])
        for l in range(args.levels-1, -1, -1):
            band = num[l] / np.maximum(den[l][:,:,None], 1e-6)
            out = band if l == args.levels-1 else up2(out, band.shape[:2]) + band
        merged, mask = out, den[0] > 1e-6

    disp=tone_map(merged,args.tone,args.tone_mode,args.gamma)
    if args.sharpen>0:
        disp=np.clip(disp+args.sharpen*(disp-blur_box(disp,3)),0,1)
    eq=(np.clip(disp,0,1)*255).astype(np.uint8)
    print('seams',seam_metric(eq,owner,mask),flush=True)
    out_path=os.path.join(args.outdir,args.output)
    write_jpg(eq,out_path)
    print('wrote',out_path,'coverage',round(float(mask.mean()),4),flush=True)

if __name__=='__main__': main()
