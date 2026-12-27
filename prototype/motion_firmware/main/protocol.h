#pragma once
#include <stdbool.h>
#include <stdint.h>
typedef enum {CMD_INVALID,CMD_STATUS,CMD_ARM,CMD_STOP,CMD_RESET,CMD_DRIVE} command_type_t;
typedef struct {command_type_t type;uint32_t seq;int left,right;} command_t;
bool parse_command(const char *line,command_t *out);
