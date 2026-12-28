#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "motion.h"
#include "protocol.h"
static motion_inputs_t safe(void){return (motion_inputs_t){.permit=true,.bumpers_clear=true,.encoders_ok=true};}
static void armed(motion_t *m,motion_inputs_t *in,uint32_t now){
    motion_init(m,true,1440);*in=safe();
    motion_step(m,*in,now,10);in->arm_switch=true;
    assert(motion_arm(m,*in,now));assert(m->armed);
}
static void stopped(motion_t *m){assert(!m->armed);assert(!m->wheel[0].output);assert(!m->wheel[1].output);}
int main(void){
    motion_t m;motion_inputs_t in=safe();command_t c;
    motion_init(&m,false,1440);
    motion_step(&m,in,10,10);in.arm_switch=true;
    assert(!motion_arm(&m,in,10));assert(!motion_drive(&m,1,80,80,10));stopped(&m);
    motion_init(&m,true,1440);assert(!motion_arm(&m,in,10)); /* must release after boot */
    armed(&m,&in,100);
    assert(!motion_drive(&m,1,81,0,100));
    assert(motion_drive(&m,1,80,80,100));
    assert(!motion_drive(&m,1,10,10,200)); /* duplicate */
    assert(!motion_drive(&m,0,10,10,200)); /* old */
    assert(!motion_drive(&m,2,-80,80,200)); /* reversal requires zero and stop */
    for(uint32_t now=110;now<=340;now+=10){in.delta[0]=in.delta[1]=4;motion_step(&m,in,now,10);assert(m.wheel[0].output>=0&&m.wheel[0].output<=250);}
    assert(!motion_drive(&m,2,80,80,350)); /* stale cannot resurrect */
    motion_step(&m,in,350,10);assert(m.faults&FAULT_TIMEOUT);stopped(&m);
    assert(!motion_reset(&m,in));in.arm_switch=false;in.delta[0]=in.delta[1]=0;
    motion_step(&m,in,360,10);assert(motion_reset(&m,in));
    in.arm_switch=true;assert(motion_arm(&m,in,370));
    assert(!motion_drive(&m,1,20,20,370));assert(motion_drive(&m,2,20,20,370));
    in.bumpers_clear=false;motion_step(&m,in,380,10);assert(m.faults&FAULT_BUMPER);stopped(&m);
    armed(&m,&in,100);in.permit=false;motion_step(&m,in,110,10);assert(m.faults&FAULT_INTERLOCK);stopped(&m);
    armed(&m,&in,100);in.arm_switch=false;motion_step(&m,in,110,10);stopped(&m);
    armed(&m,&in,100);in.encoders_ok=false;motion_step(&m,in,110,10);assert(m.faults&FAULT_ENCODER);stopped(&m);
    armed(&m,&in,100);motion_step(&m,in,200,100);assert(m.faults&FAULT_TIMING);stopped(&m);
    armed(&m,&in,100);in.delta[0]=1000;motion_step(&m,in,110,10);assert(m.faults&FAULT_OVERSPEED);stopped(&m);
    armed(&m,&in,100);assert(motion_drive(&m,1,80,80,100));in.delta[0]=-2;motion_step(&m,in,110,10);assert(m.faults&FAULT_WRONG_DIR);stopped(&m);
    armed(&m,&in,100);
    for(uint32_t now=110;now<1500&&m.armed;now+=10){
        assert(motion_drive(&m,now,80,-80,now));motion_step(&m,in,now,10);
        assert(m.wheel[0].output<=250&&m.wheel[1].output>=-250);
    }
    assert(m.faults&FAULT_STALL);stopped(&m);
    armed(&m,&in,UINT32_MAX-100);assert(motion_drive(&m,1,10,10,UINT32_MAX-100));
    motion_step(&m,in,100,10);assert(m.armed);motion_step(&m,in,150,10);assert(m.faults&FAULT_TIMEOUT);stopped(&m);
    assert(parse_command("DRIVE 4294967295 -80 80",&c)&&c.seq==UINT32_MAX&&c.left==-80&&c.right==80);
    const char *bad[]={"DRIVE 4294967296 0 0","DRIVE 1 81 0","DRIVE 1 -81 0","DRIVE 1 0 0 junk","DRIVE -1 0 0","DRIVE 1  0 0","DRIVE 1 0","DRIVE 1 +0 0","DRIVE 1 999999999999999 0","STOP ","","ARM\r"};
    for(unsigned i=0;i<sizeof(bad)/sizeof(*bad);i++)assert(!parse_command(bad[i],&c));
    assert(parse_command("STOP",&c)&&c.type==CMD_STOP);
    assert(parse_command("STATUS",&c)&&c.type==CMD_STATUS);
    puts("Motion state machine and protocol tests passed");
}
