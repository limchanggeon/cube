# EPSBAT TLM beacon 예제 — libepsbat + libtxu + libhdc1080 동시 링크 (Linux/ARM 타겟 전용)
#
# 라이브러리(.a/.so)는 각 배포 패키지에서 `make dist` 후 생성된다.
# 경로가 다르면 EPS_DIR / TXU_DIR / HDC_DIR 을 make 인자로 덮어쓴다:
#   make EPS_DIR=/path/to/epsbat/lib TXU_DIR=/path/to/txu HDC_DIR=/path/to/hdc1080/lib

CC      ?= gcc
CFLAGS  ?= -std=c99 -Wall -Wextra -O2

# 헤더/라이브러리 경로 (본 예제 폴더 기준 상대경로 기본값)
EPS_DIR ?= ../../Release_ITSDL_EPSBAT_20260712/library
TXU_DIR ?= ../../ITSDL_TXU_TEST_CODE
HDC_DIR ?= ../../Release_HDC1080_20260715/library

INCLUDES    = -I$(EPS_DIR) -I$(TXU_DIR) -I$(HDC_DIR)
STATIC_LIBS = $(EPS_DIR)/libepsbat.a $(TXU_DIR)/libtxu.a $(HDC_DIR)/libhdc1080.a

# 방법 1 (권장): 정적 링크 — 실행 파일에 라이브러리 포함, 어디서든 실행
# libhdc1080은 내부에서 pthread mutex를 사용하므로 -lpthread 필요
eps_beacon: eps_beacon.c
	$(CC) $(CFLAGS) $(INCLUDES) eps_beacon.c $(STATIC_LIBS) -lpthread -o eps_beacon

# 방법 2: 공유 링크 — .so 를 실행 파일 옆에서 로드
shared: eps_beacon.c
	$(CC) $(CFLAGS) $(INCLUDES) eps_beacon.c \
	    -L$(EPS_DIR) -L$(TXU_DIR) -L$(HDC_DIR) -lepsbat -ltxu -lhdc1080 -lpthread \
	    -Wl,-rpath,'$$ORIGIN' -o eps_beacon

clean:
	rm -f eps_beacon

.PHONY: shared clean
