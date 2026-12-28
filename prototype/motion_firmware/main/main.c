#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "sdkconfig.h"
#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/pulse_cnt.h"
#include "driver/uart.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "motion.h"
#include "protocol.h"

#ifndef CONFIG_RIPLEY_BENCH_OUTPUT
#define CONFIG_RIPLEY_BENCH_OUTPUT 0
#endif
#ifndef CONFIG_RIPLEY_INVERT_LEFT_ENCODER
#define CONFIG_RIPLEY_INVERT_LEFT_ENCODER 0
#endif
#ifndef CONFIG_RIPLEY_INVERT_RIGHT_ENCODER
#define CONFIG_RIPLEY_INVERT_RIGHT_ENCODER 0
#endif
#ifndef CONFIG_RIPLEY_INVERT_LEFT_DIR
#define CONFIG_RIPLEY_INVERT_LEFT_DIR 0
#endif
#ifndef CONFIG_RIPLEY_INVERT_RIGHT_DIR
#define CONFIG_RIPLEY_INVERT_RIGHT_DIR 0
#endif

#define PORT UART_NUM_1
#define CONTROL_MS 10
static const gpio_num_t pwm_pin[2]={GPIO_NUM_4,GPIO_NUM_5};
static const gpio_num_t dir_pin[2]={GPIO_NUM_6,GPIO_NUM_7};
static const gpio_num_t enc_a[2]={GPIO_NUM_8,GPIO_NUM_10};
static const gpio_num_t enc_b[2]={GPIO_NUM_9,GPIO_NUM_13};
static const gpio_num_t bump[4]={GPIO_NUM_16,GPIO_NUM_17,GPIO_NUM_18,GPIO_NUM_21};
#define PERMIT GPIO_NUM_14
#define ARM_SWITCH GPIO_NUM_15
static const bool dir_invert[2]={CONFIG_RIPLEY_INVERT_LEFT_DIR,CONFIG_RIPLEY_INVERT_RIGHT_DIR};
static const bool enc_invert[2]={CONFIG_RIPLEY_INVERT_LEFT_ENCODER,CONFIG_RIPLEY_INVERT_RIGHT_ENCODER};
static pcnt_unit_handle_t enc[2];
static int previous[2];
static motion_t motion;
static QueueHandle_t replies;
static const char *TAG="ripley_motion";

typedef struct {
    motion_t state;
    motion_inputs_t in;
    bool accepted;
    command_type_t command;
} snapshot_t;

static void tx_task(void *arg){
    (void)arg;
    snapshot_t s;
    char msg[384];
    for(;;){
        if(xQueueReceive(replies,&s,portMAX_DELAY)==pdTRUE){
            int n=snprintf(msg,sizeof(msg),
                "{\"v\":1,\"cmd\":%d,\"ok\":%s,\"bench\":%s,\"armed\":%s,"
                "\"faults\":%" PRIu32 ",\"seq_seen\":%s,\"seq\":%" PRIu32 ","
                "\"permit\":%s,\"arm_switch\":%s,\"bumpers_clear\":%s,\"encoders_ok\":%s,"
                "\"left_mm_s\":%d,\"right_mm_s\":%d,\"left_duty\":%d,\"right_duty\":%d,"
                "\"navigation_ready\":false}\n",
                (int)s.command,s.accepted?"true":"false",s.state.enabled?"true":"false",
                s.state.armed?"true":"false",s.state.faults,s.state.seq_seen?"true":"false",s.state.seq,
                s.in.permit?"true":"false",s.in.arm_switch?"true":"false",
                s.in.bumpers_clear?"true":"false",s.in.encoders_ok?"true":"false",
                (int)s.state.wheel[0].speed,(int)s.state.wheel[1].speed,
                s.state.wheel[0].output,s.state.wheel[1].output);
            if(n>0&&n<(int)sizeof(msg))uart_write_bytes(PORT,msg,n);
        }
    }
}
static void reply(command_type_t c,bool ok,motion_inputs_t in){
    snapshot_t s={.state=motion,.in=in,.accepted=ok,.command=c};
    /* Status is best effort. Never block motor control on serial TX. */
    xQueueOverwrite(replies,&s);
}

static void init_encoder(int i){
    pcnt_unit_config_t u={.low_limit=-30000,.high_limit=30000,.flags.accum_count=1};
    ESP_ERROR_CHECK(pcnt_new_unit(&u,&enc[i]));
    pcnt_glitch_filter_config_t filter={.max_glitch_ns=1000};
    ESP_ERROR_CHECK(pcnt_unit_set_glitch_filter(enc[i],&filter));
    pcnt_chan_config_t ac={.edge_gpio_num=enc_a[i],.level_gpio_num=enc_b[i]};
    pcnt_chan_config_t bc={.edge_gpio_num=enc_b[i],.level_gpio_num=enc_a[i]};
    pcnt_channel_handle_t a,b;
    ESP_ERROR_CHECK(pcnt_new_channel(enc[i],&ac,&a));
    ESP_ERROR_CHECK(pcnt_new_channel(enc[i],&bc,&b));
    ESP_ERROR_CHECK(pcnt_channel_set_edge_action(a,PCNT_CHANNEL_EDGE_ACTION_DECREASE,PCNT_CHANNEL_EDGE_ACTION_INCREASE));
    ESP_ERROR_CHECK(pcnt_channel_set_level_action(a,PCNT_CHANNEL_LEVEL_ACTION_KEEP,PCNT_CHANNEL_LEVEL_ACTION_INVERSE));
    ESP_ERROR_CHECK(pcnt_channel_set_edge_action(b,PCNT_CHANNEL_EDGE_ACTION_INCREASE,PCNT_CHANNEL_EDGE_ACTION_DECREASE));
    ESP_ERROR_CHECK(pcnt_channel_set_level_action(b,PCNT_CHANNEL_LEVEL_ACTION_KEEP,PCNT_CHANNEL_LEVEL_ACTION_INVERSE));
    ESP_ERROR_CHECK(pcnt_unit_add_watch_point(enc[i],-30000));
    ESP_ERROR_CHECK(pcnt_unit_add_watch_point(enc[i],30000));
    ESP_ERROR_CHECK(pcnt_unit_enable(enc[i]));
    ESP_ERROR_CHECK(pcnt_unit_clear_count(enc[i]));
    ESP_ERROR_CHECK(pcnt_unit_start(enc[i]));
    ESP_ERROR_CHECK(pcnt_unit_get_count(enc[i],&previous[i]));
}

static motion_inputs_t read_inputs(void){
    motion_inputs_t in={.permit=gpio_get_level(PERMIT)==0,
        .arm_switch=gpio_get_level(ARM_SWITCH)==0,.bumpers_clear=true,.encoders_ok=true};
    for(int i=0;i<4;i++)if(gpio_get_level(bump[i])!=0)in.bumpers_clear=false;
    for(int i=0;i<2;i++){
        int n;
        if(pcnt_unit_get_count(enc[i],&n)!=ESP_OK){in.encoders_ok=false;continue;}
        uint32_t diff=(uint32_t)n-(uint32_t)previous[i];
        int64_t delta=diff<=INT32_MAX?(int64_t)diff:(int64_t)diff-INT64_C(4294967296);
        previous[i]=n;
        if(delta>100000||delta< -100000){in.encoders_ok=false;continue;}
        in.delta[i]=(int32_t)(enc_invert[i]?-delta:delta);
    }
    return in;
}
static bool apply_output(void){
    bool ok=true;
    for(int i=0;i<2;i++){
        int value=(CONFIG_RIPLEY_BENCH_OUTPUT && motion.armed && !motion.faults)?motion.wheel[i].output:0;
        uint32_t duty=(uint32_t)(value<0?-value:value)*1023/1000;
        if(value && gpio_set_level(dir_pin[i],(value>0)^dir_invert[i])!=ESP_OK){ok=false;break;}
        if(ledc_set_duty(LEDC_LOW_SPEED_MODE,(ledc_channel_t)i,duty)!=ESP_OK ||
           ledc_update_duty(LEDC_LOW_SPEED_MODE,(ledc_channel_t)i)!=ESP_OK){ok=false;break;}
    }
    if(!ok){
        motion_fault(&motion,FAULT_DRIVER);
        for(int i=0;i<2;i++)ledc_stop(LEDC_LOW_SPEED_MODE,(ledc_channel_t)i,0);
    }
    return ok;
}
static void handle(char *line,motion_inputs_t in,uint32_t now){
    command_t cmd;
    bool ok=parse_command(line,&cmd);
    if(ok){
        switch(cmd.type){
        case CMD_ARM:ok=motion_arm(&motion,in,now);break;
        case CMD_STOP:motion_disarm(&motion);break;
        case CMD_RESET:ok=motion_reset(&motion,in);break;
        case CMD_DRIVE:ok=motion_drive(&motion,cmd.seq,cmd.left,cmd.right,now);break;
        case CMD_STATUS:break;
        default:ok=false;break;
        }
    }
    reply(cmd.type,ok,in);
}
static void poll_serial(motion_inputs_t in,uint32_t now){
    static char line[64];static size_t used;static bool discard;
    uint8_t chunk[64];
    /* Reject a backed-up link rather than replaying queued movement. */
    size_t pending=0;
    if(uart_get_buffered_data_len(PORT,&pending)!=ESP_OK || pending>128){
        uart_flush_input(PORT);
        used=0;discard=true;
        motion_fault(&motion,FAULT_SERIAL);
        apply_output();
        return;
    }
    /* Bound the amount of parsing done during a control cycle. */
    int n=uart_read_bytes(PORT,chunk,sizeof(chunk),0);
    if(n<0){motion_fault(&motion,FAULT_SERIAL);apply_output();return;}
    for(int i=0;i<n;i++){
        uint8_t b=chunk[i];
        if(b=='\n'){
            if(!discard){
                if(used&&line[used-1]=='\r')--used;
                line[used]=0;handle(line,in,now);
                /* STOP takes effect before any further buffered commands. */
                if(!motion.armed)apply_output();
            }
            used=0;discard=false;
        }else if(!discard){
            if(used>=sizeof(line)-1 || b==0 || (b<32&&b!='\r') || b>126)discard=true;
            else line[used++]=(char)b;
        }
    }
}
static void init_outputs(void){
    gpio_config_t out={.pin_bit_mask=(1ULL<<4)|(1ULL<<5)|(1ULL<<6)|(1ULL<<7),
      .mode=GPIO_MODE_OUTPUT};
    ESP_ERROR_CHECK(gpio_config(&out));
    for(int i=0;i<2;i++){ESP_ERROR_CHECK(gpio_set_level(pwm_pin[i],0));ESP_ERROR_CHECK(gpio_set_level(dir_pin[i],0));}
    ledc_timer_config_t timer={.speed_mode=LEDC_LOW_SPEED_MODE,.duty_resolution=LEDC_TIMER_10_BIT,
        .timer_num=LEDC_TIMER_0,.freq_hz=20000,.clk_cfg=LEDC_AUTO_CLK};
    ESP_ERROR_CHECK(ledc_timer_config(&timer));
    for(int i=0;i<2;i++){
        ledc_channel_config_t ch={.gpio_num=pwm_pin[i],.speed_mode=LEDC_LOW_SPEED_MODE,
          .channel=(ledc_channel_t)i,.timer_sel=LEDC_TIMER_0,.duty=0,.hpoint=0};
        ESP_ERROR_CHECK(ledc_channel_config(&ch));
    }
}
void app_main(void){
    init_outputs();
    gpio_config_t input={.pin_bit_mask=(1ULL<<PERMIT)|(1ULL<<ARM_SWITCH)|(1ULL<<16)|(1ULL<<17)|(1ULL<<18)|(1ULL<<21),
       .mode=GPIO_MODE_INPUT,.pull_up_en=GPIO_PULLUP_ENABLE,.intr_type=GPIO_INTR_DISABLE};
    ESP_ERROR_CHECK(gpio_config(&input));
    motion_init(&motion,CONFIG_RIPLEY_BENCH_OUTPUT,CONFIG_RIPLEY_COUNTS_PER_REV);
    init_encoder(0);init_encoder(1);
    uart_config_t u={.baud_rate=115200,.data_bits=UART_DATA_8_BITS,
        .parity=UART_PARITY_DISABLE,.stop_bits=UART_STOP_BITS_1,.flow_ctrl=UART_HW_FLOWCTRL_DISABLE,
        .source_clk=UART_SCLK_DEFAULT};
    ESP_ERROR_CHECK(uart_param_config(PORT,&u));
    ESP_ERROR_CHECK(uart_set_pin(PORT,GPIO_NUM_11,GPIO_NUM_12,UART_PIN_NO_CHANGE,UART_PIN_NO_CHANGE));
    ESP_ERROR_CHECK(uart_driver_install(PORT,1024,1024,0,NULL,0));
    replies=xQueueCreate(1,sizeof(snapshot_t));
    ESP_ERROR_CHECK(replies?ESP_OK:ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(tx_task,"motion_reply",4096,NULL,4,NULL)==pdPASS?ESP_OK:ESP_ERR_NO_MEM);
    ESP_LOGI(TAG,"Motion prototype: bench PWM %s, navigation disabled",motion.enabled?"enabled":"disabled");
    TickType_t wake=xTaskGetTickCount();
    uint32_t last=(uint32_t)(esp_timer_get_time()/1000);
    for(;;){
        vTaskDelayUntil(&wake,pdMS_TO_TICKS(CONTROL_MS));
        uint32_t now=(uint32_t)(esp_timer_get_time()/1000);
        motion_inputs_t in=read_inputs();
        motion_step(&motion,in,now,now-last);last=now;
        apply_output();
        poll_serial(in,now);
    }
}
