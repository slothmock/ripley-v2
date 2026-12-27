#include "motion.h"
#include <math.h>
#include <string.h>

static float clamp(float x,float lo,float hi){return x<lo?lo:x>hi?hi:x;}
static void clear_wheel(wheel_state_t *w) {
    w->ramp=0; w->integral=0; w->target=0; w->output=0;
    w->stalled_ms=0; w->wrong_ms=0;
}
void motion_init(motion_t *m,bool enabled,unsigned counts_per_rev){
    memset(m,0,sizeof(*m)); m->enabled=enabled; m->counts_per_rev=counts_per_rev;
    if(counts_per_rev<100 || counts_per_rev>20000) m->faults=FAULT_ENCODER;
}
void motion_disarm(motion_t *m){
    m->armed=false; m->arm_released=false;
    for(int i=0;i<2;i++) clear_wheel(&m->wheel[i]);
}
void motion_fault(motion_t *m,uint32_t faults){m->faults|=faults; motion_disarm(m);}
bool motion_reset(motion_t *m,motion_inputs_t in){
    if(m->armed||(m->faults & FAULT_DRIVER)||in.arm_switch||!in.permit||!in.bumpers_clear||!in.encoders_ok||
       m->counts_per_rev<100||m->counts_per_rev>20000) return false;
    for(int i=0;i<2;i++) if(fabsf(m->wheel[i].speed)>5) return false;
    motion_disarm(m); m->faults=0; m->arm_released=true; return true;
}
bool motion_arm(motion_t *m,motion_inputs_t in,uint32_t now){
    if(m->armed||!m->enabled||m->faults||!m->arm_released||
       !in.permit||!in.arm_switch||!in.bumpers_clear||!in.encoders_ok) return false;
    for(int i=0;i<2;i++) if(fabsf(m->wheel[i].speed)>5) return false;
    m->armed=true; m->arm_released=false; m->last_command_ms=now; return true;
}
bool motion_drive(motion_t *m,uint32_t seq,int left,int right,uint32_t now){
    if(!m->armed||m->faults||left < -MOTION_MAX_MM_S||left>MOTION_MAX_MM_S||
       right < -MOTION_MAX_MM_S||right>MOTION_MAX_MM_S||
       (uint32_t)(now-m->last_command_ms)>=MOTION_TIMEOUT_MS||
       (m->seq_seen && seq<=m->seq)) return false;
    if((m->wheel[0].target>0&&left<0)||(m->wheel[0].target<0&&left>0)||
       (m->wheel[1].target>0&&right<0)||(m->wheel[1].target<0&&right>0)) return false;
    m->seq_seen=true; m->seq=seq; m->last_command_ms=now;
    m->wheel[0].target=left; m->wheel[1].target=right; return true;
}
void motion_step(motion_t *m,motion_inputs_t in,uint32_t now,uint32_t dt){
    uint32_t fault=0;
    if(!in.permit) fault|=FAULT_INTERLOCK;
    if(!in.bumpers_clear) fault|=FAULT_BUMPER;
    if(!in.encoders_ok||!m->counts_per_rev) fault|=FAULT_ENCODER;
    if(dt==0||dt>MOTION_MAX_STEP_MS) fault|=FAULT_TIMING;
    if(fault) {motion_fault(m,fault); return;}
    float scale=MOTION_PITCH_MM*1000.0f/(m->counts_per_rev*dt);
    for(int i=0;i<2;i++){
        wheel_state_t *w=&m->wheel[i];
        w->speed=in.delta[i]*scale;
        if(fabsf(w->speed)>160) fault|=FAULT_OVERSPEED;
    }
    if(fault){motion_fault(m,fault);return;}
    if(!m->armed){
        if(!in.arm_switch) m->arm_released=true;
        return;
    }
    if(!in.arm_switch){motion_disarm(m);return;}
    if((uint32_t)(now-m->last_command_ms)>=MOTION_TIMEOUT_MS){
        motion_fault(m,FAULT_TIMEOUT);return;
    }
    for(int i=0;i<2;i++){
        wheel_state_t *w=&m->wheel[i];
        if(!w->target){clear_wheel(w);continue;}
        int sign=w->target>0?1:-1;
        /* No powered reversal while the old direction is moving.
         * Ramp down to zero or command zero and wait for a stop. */
        if(w->ramp*sign<0 || w->speed*sign < -5){
            if(w->speed*sign < -10){
                fault|=FAULT_WRONG_DIR;
            }
            w->ramp=0;w->integral=0;w->output=0;w->stalled_ms=0;
            continue;
        }
        w->wrong_ms=0;
        w->ramp+=clamp(w->target-w->ramp,-100.0f*dt/1000,100.0f*dt/1000);
        float error=fabsf(w->ramp)-w->speed*sign;
        /* Provisional bench PI. Clamp integrator and duty; tune on stand. */
        w->integral=clamp(w->integral+error*dt*0.002f,0,MOTION_MAX_DUTY);
        int duty=(int)clamp(3*error+w->integral,0,MOTION_MAX_DUTY);
        w->output=sign*duty;
        if(fabsf(w->ramp)>=20 && duty>=80 && fabsf(w->speed)<3){
            w->stalled_ms+=dt; if(w->stalled_ms>=MOTION_STALL_MS)fault|=FAULT_STALL;
        }else w->stalled_ms=0;
    }
    if(fault) motion_fault(m,fault);
}
