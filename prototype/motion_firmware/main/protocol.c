#include "protocol.h"
#include "motion.h"
#include <string.h>
#include <limits.h>

static bool number(const char **p,uint32_t max,uint32_t *v){
    if(**p<'0'||**p>'9')return false;
    uint32_t n=0;
    while(**p>='0'&&**p<='9'){
        uint32_t d=(uint32_t)(**p-'0');
        if(n>max/10 || (n==max/10 && d>max%10))return false;
        n=n*10+d; ++*p;
    }
    *v=n;return true;
}
static bool signed_speed(const char **p,int *v){
    bool neg=**p=='-'; if(neg)++*p;
    uint32_t n;
    if(!number(p,MOTION_MAX_MM_S,&n))return false;
    *v=neg?-(int)n:(int)n;return true;
}
bool parse_command(const char *line,command_t *out){
    *out=(command_t){0};
    if(!strcmp(line,"STATUS"))out->type=CMD_STATUS;
    else if(!strcmp(line,"ARM"))out->type=CMD_ARM;
    else if(!strcmp(line,"STOP"))out->type=CMD_STOP;
    else if(!strcmp(line,"RESET"))out->type=CMD_RESET;
    else if(!strncmp(line,"DRIVE ",6)){
        const char *p=line+6;
        if(!number(&p,UINT32_MAX,&out->seq)||*p++!=' '||
           !signed_speed(&p,&out->left)||*p++!=' '||
           !signed_speed(&p,&out->right)||*p)return false;
        out->type=CMD_DRIVE;
    }else return false;
    return true;
}
