"""Run inside a disposable host-only guest with loopback assignments and a mock upstream."""
import struct,socket,time,sys,ssl,urllib.request,urllib.error,concurrent.futures
from pathlib import Path
loop='127.0.0.1'
sslctx=ssl.create_default_context(cafile='lan.crt')
def check(port,path,ok=200):
 r=urllib.request.Request(f'https://127.0.0.1:{port}'+path,data=b'{}',headers={'Authorization':'Bearer '+Path('snmp.fixture').read_text(),'Content-Type':'application/json'})
 try:
  with urllib.request.urlopen(r,context=sslctx,timeout=8) as res:code=res.status
 except urllib.error.HTTPError as e:code=e.code
 assert code==ok,code
def put32(*values):return struct.pack('!%dI'%len(values),*values)
def raw(kind,data):
 assert len(data)<128
 return bytes([kind,len(data)])+data
def trap():
 oid=raw(6,bytes.fromhex('2b060106030101040100'))
 val=raw(6,bytes.fromhex('2b0601060301010503'))
 return raw(48,raw(2,b'\x01')+raw(4,Path("snmp.fixture").read_bytes())+raw(167,bytes.fromhex('020101020100020100')+raw(48,raw(48,oid+val))))
def sf():
 ip=bytes.fromhex('450000280001000040060000c0000201c6336401')+bytes.fromhex('271001bb00000000000000005002000000000000')
 data=put32(11,64,4,len(ip))+ip
 sample=put32(1,5,100,1000,0,2,3,1,1,len(data))+data
 return put32(5,1,0x7f000001,1,1,3600000,1,1,len(sample))+sample
def nf(n):
 header=struct.pack('!HHIIIIBBH',5,25,1000000,int(time.time()),0,n,0,0,0)
 rec=struct.pack('!IIIHHIIIIHHBBBBHHBBH',0xc0000201,0xc6336401,0,1,2,2,128,990000,999999,10000,443,0,2,6,0,0,0,24,24,0)
 return header+rec*25
def deliver(seconds):
 sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
 sock.bind((loop,0))
 sock.sendto(sf(),(loop,6343));sock.sendto(trap(),(loop,162))
 msg=b'<14>1 2026-12-27T11:54:00Z simulated switch - - - '+b'A'*452
 start=time.monotonic()
 for i in range(seconds*200):
  sock.sendto(nf(i*25),(loop,2055))
  for j in range(5):sock.sendto(msg,(loop,514))
  time.sleep(max(0,start+(i+1)*.005-time.monotonic()))
 print("sent",seconds*5000,'flows',seconds*1000,'logs',round(time.monotonic()-start,3),'seconds')
if __name__=='__main__':
 if len(sys.argv) != 2 or not sys.argv[1].isdigit() or not 1 <= int(sys.argv[1]) <= 120:
  raise SystemExit("Usage: collector_mixed.py <seconds between 1 and 120>")
 seconds=int(sys.argv[1])
 if seconds:
  check(443,'/api/v1/system/health',403);check(4318,'/v1/traces');check(443,'/api/v1/agents/results/host')
  with concurrent.futures.ThreadPoolExecutor(8) as pool:
   list(pool.map(lambda i:check(443,'/api/v1/agents/heartbeat'),range(100)))
  print("relay tests passed")
 deliver(seconds)
