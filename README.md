# TCP 재전송 큐를 다시 설계하다

**최근 버퍼 16개를 따로 보관하면 TCP 전송 비용이 얼마나 달라질까?**

Linux 5.4.214 · ARM64 · 리눅스 시스템 응용 설계 팀 프로젝트

서버는 짧은 TCP 응답을 보낼 때마다 버퍼를 재전송 큐 끝에 붙이고, 누적 ACK가 오면 확인된 버퍼를 앞에서부터 꺼냅니다. Linux 5.4.214는 이 큐를 RB 트리 하나로 관리합니다. 그래서 잠깐 머물다 바로 ACK되는 버퍼도 트리에 넣었다가 지우고, 그때마다 트리 균형을 맞춥니다.

이 프로젝트는 **최근 버퍼 16개를 이중 연결 리스트에 따로 두고, 16개를 넘으면 가장 오래된 버퍼를 트리 끝으로 옮기는 하이브리드 큐(V4)**를 구현했습니다. 그리고 기존 RB 트리 큐(V3)와 TCP 동작, 큐 연산 시간, 전송 CPU 비용을 비교했습니다.

| 질문 | 결과 |
| --- | --- |
| 자료구조를 바꿔도 TCP 동작은 같을까? | 송수신·패킷 시험 42개 통과, ACK/SACK 상태 139단계 모두 일치 |
| 큐 연산은 빨라졌을까? | 빈 큐에 16개 삽입 −59%, 16개 큐 삭제 −46.5% (항목당 시간) |
| 전송 전체의 CPU 비용은 줄었을까? | 수신 바이트당 CPU 시간 +0.32% (95% 구간 −0.10% ~ +0.81%). 목표 −3%에는 미달 |

저장소에는 Linux 5.4.214 전체 소스가 들어 있습니다. 프로젝트에서 바꾼 커널 파일은 [4절](#4-저장소-구조)에 정리했습니다.

## 목차

1. [문제와 가설](#1-문제와-가설)
2. [설계](#2-설계)
3. [팀 구성과 도메인별 구현](#3-팀-구성과-도메인별-구현)
4. [저장소 구조](#4-저장소-구조)
5. [빌드 설정](#5-빌드-설정)
6. [검증 결과](#6-검증-결과)
7. [성능 결과](#7-성능-결과)
8. [결론과 한계](#8-결론과-한계)
9. [문서 안내](#9-문서-안내)

## 1. 문제와 가설

TCP 송신자는 보낸 데이터를 ACK가 올 때까지 재전송 큐에 보관합니다. Linux 5.4.214에서 이 큐는 `struct sock`의 RB 트리(`tcp_rtx_queue`) 하나입니다.

- 새 데이터는 항상 큐의 끝에 붙지만, `tcp_rbtree_insert()`는 루트부터 위치를 찾고 트리 균형을 맞춥니다.
- 누적 ACK가 오면 앞에서부터 노드를 지우고, 삭제할 때마다 필요하면 다시 균형을 맞춥니다.

짧은 응답을 주고받는 연결에서는 버퍼가 트리에 잠깐 들어갔다가 곧바로 ACK되어 빠집니다. 그래서 이런 가설을 세웠습니다.

> 최근 K개 이내의 버퍼가 트리로 옮겨지기 전에 ACK되어 제거되는 흐름에서는, 트리 삽입·삭제와 균형 조정을 피할 수 있다.

이 가설이 항상 이득이라는 뜻은 아닙니다. 큐가 길게 유지되면 새 버퍼를 넣을 때마다 리스트의 가장 오래된 버퍼를 트리로 옮겨야 해서, 비용을 뒤로 미루는 것에 그칠 수 있습니다. 그래서 이득과 손해를 모두 측정했습니다.

## 2. 설계

### 2.1 자료구조

```text
낮은 시퀀스 / 오래된 데이터                   높은 시퀀스 / 최근 데이터
T: RB 트리 [a, b, c, ...]          L: [x] <-> [y] <-> [z]   (최대 K개)

전체 큐 순서 = T의 중위 순회 → L의 순서
각 skb는 T 또는 L 중 한 곳에만 속한다.
L이 K개를 넘으면 L의 첫 노드를 T의 가장 오른쪽으로 옮긴다(승격).
```

- 리스트에서는 `skb->list`만, 트리에서는 `skb->rbnode`만 씁니다. 새 per-skb 필드나 별도 메모리 할당은 없습니다.
- `struct tcp_sock`에 리스트 헤드, 트리 첫·끝 노드 캐시, 리스트 길이를 추가했습니다.
- skb가 트리와 리스트 중 어디에 속하는지는 리스트 첫 노드의 시퀀스 번호와 비교해 O(1)로 판단합니다. 비교는 TCP 직렬번호 규칙(`before()`)을 따릅니다.
- 분할·SACK 병합처럼 버퍼 경계가 바뀌는 작업은 prepare/commit 토큰으로 변경 전 소속을 저장해 두고 처리합니다.
- B·C 호출부는 같은 `rtx_*` 함수만 부르고, 저장 방식은 빌드 옵션으로 바꿔 끼웁니다. RB 어댑터 도입 전후로 비교한 TCP 오브젝트 7개의 기계어가 같았습니다. 즉 이 빌드에서 API가 추가한 명령은 0개입니다.

### 2.2 리스트를 고른 이유

최근 버퍼 영역은 끝에 붙이기, 앞에서 빼기, SACK 병합으로 빈 버퍼를 중간에서 빼기가 자주 일어납니다. 이중 연결 리스트는 포인터를 이미 알고 있는 버퍼를 앞뒤 링크만 바꿔 O(1)에 뺄 수 있습니다. 대신 번호로 찾을 때는 순회해야 하므로 길이를 K개로 제한했습니다. 정렬 배열·원형 버퍼·단일 연결 리스트와의 비교는 [design.md](rtx-project/docs/design.md)에 있습니다.

### 2.3 빌드 구성

| 이름 | 구성 | 용도 |
| --- | --- | --- |
| V0 | 원본 Linux 5.4.214 | 기준선 |
| V1 | 공통 API(`rtx_*`)로 호출부만 전환, RB 트리 그대로 | API 전환이 동작을 바꾸지 않는지 확인 |
| V3 | RB 트리 + 끝 노드 캐시 + 끝 직접 삽입 | 성능 비교 기준 |
| V4 | 하이브리드(K=16) + 끝 노드 캐시 + 끝 직접 삽입 | 제안 구조 |

## 3. 팀 구성과 도메인별 구현

송신 경로(B)와 ACK 처리 경로(C)는 같은 공통 큐 API를 호출합니다. 저장 방식(RB 트리 또는 하이브리드)은 커널 빌드 설정으로 고릅니다.

```text
   B: 송신·분할·재전송          C: ACK·SACK 처리
              \                    /
               v                  v
        A: 공통 큐 API  include/net/tcp_rtx.h
               |                  |
         HYBRID 끔            HYBRID 켬
         RB 트리 전체          RB 트리 + 최근 리스트(K)

        D: ARM64 빌드·부팅 자동화, 정확성·성능 비교
```

| 도메인 | 담당 | 구현한 내용 |
| --- | --- | --- |
| A 큐 코어·통합 | 이시형 | 공통 큐 API(`rtx_*`)와 RB 어댑터, 분할 prepare/commit 계약, 초기화·정리 경로 정리, 측정 카운터와 `/proc/rtx_stats`(ACK 시점 큐 길이 히스토그램), 커널 자체 테스트, 독립 Python 기준 모델과의 동등성 시험·변이 시험 |
| B 송신·재전송 | 임도현 | 송신 경로 호출부 전환(`tcp_output.c`, `tcp.c`), 새 버퍼를 리스트 끝에 붙이고 K개를 넘으면 가장 오래된 버퍼를 트리로 승격, `tcp_fragment()` 분할 연결, 트리 끝 캐시·끝 직접 삽입(CACHE·TAIL), 하이브리드 backend 통합, 분할 경계·실패 경로 회귀 시험 |
| C ACK·SACK 처리 | 안준형 | ACK/SACK 수신 경로 호출부 전환(`tcp_input.c` 12곳), 누적 ACK 정리, SACK 검색 `rtx_find_cover()`(트리 검색과 리스트 순회 분기), SACK shift/merge 경로 검토, 호출부 카운터, 트리·리스트 경계 검색 시험, 실제 SACK 옵션을 넣은 ACK 회귀 시험과 스트레스 시험 |
| D 실험·재현성 | 김승범 | ARM64(UTM·vfkit·QEMU) 커널 빌드·설치·부팅 자동화, 실제 TCP·패킷 시험, RB/하이브리드 상태 대조, 큐 길이 분포와 CPU 비용 측정, 결과 분석 스크립트 |

## 4. 저장소 구조

### 4.1 커널 변경 파일

| 파일 | 내용 |
| --- | --- |
| `include/net/tcp_rtx.h` | 공통 큐 API, RB/하이브리드 backend, 승격, 분할·shift 토큰, 디버그 검사 |
| `include/linux/tcp.h` | `struct tcp_sock`에 리스트 헤드·트리 캐시·리스트 길이 추가 |
| `include/net/tcp.h` | 기존 head/tail/unlink helper를 공통 API로 위임 |
| `net/ipv4/tcp_output.c` | 송신·분할·재전송 경로를 공통 API로 전환 (B) |
| `net/ipv4/tcp_input.c` | ACK/SACK 처리 경로를 공통 API로 전환 (C) |
| `net/ipv4/tcp.c`, `tcp_minisocks.c` | 소켓 초기화·정리, 자식 소켓 복사 |
| `net/ipv4/tcp_rtx_selftest.c` | 부팅 시 실행하는 커널 자체 테스트 |
| `net/ipv4/tcp_rtx_stats.c` | 측정 카운터와 `/proc/rtx_stats` |
| `net/ipv4/Kconfig`, `Makefile` | 빌드 옵션 |
| `arch/x86/configs/rtx_defconfig` | 팀 공용 x86 설정 |

### 4.2 `rtx-project/`

```text
rtx-project/
├── docs/            설계, 도메인별 구현 기록, 검증 가이드
│   └── pr/          PR별 대표 문서 (변경 이유, 대안, 검증, 증거, 남은 작업)
├── evidence/        검증 로그 (A, B)
├── scripts/         ARM64 빌드·설치·부팅, TCP·패킷 시험 실행, 결과 수집
├── tests/
│   ├── integration/ 부팅 fixture (분할·ACK/SACK·힌트·회계 경계, RB/HYBRID 상태 비교)
│   ├── runtime/     실제 TCP·패킷 시험, C 스트레스 시험
│   ├── comparison/  V3·V4 성능 비교 재현 (vfkit), 포화 삽입 비교
│   ├── benchmark/   큐 연산 마이크로벤치마크
│   └── test_*.py    스크립트 단위 시험
└── tools/rtx_model/ 독립 Python 기준 모델, 하네스, 변이 시험
```

## 5. 빌드 설정

`net/ipv4/Kconfig`에 다음 옵션을 추가했습니다. 모두 기본값은 꺼져 있어서, 옵션을 켜지 않으면 기존 RB 트리 동작과 같습니다.

| 옵션 | 설명 |
| --- | --- |
| `CONFIG_TCP_RTX_CACHE` | 트리 첫·끝 노드 캐시 |
| `CONFIG_TCP_RTX_TAIL` | 순서대로 들어오는 삽입과 승격에서 트리 위치 탐색 생략 (균형 조정은 수행) |
| `CONFIG_TCP_RTX_HYBRID` | 하이브리드 큐 사용 |
| `CONFIG_TCP_RTX_RECENT_MAX` | 리스트 상한 K (skb 개수, 기본 16, 범위 1~1024) |
| `CONFIG_TCP_RTX_DEBUG` | 큐 불변식 검사 (개발용) |
| `CONFIG_TCP_RTX_STATS` | 큐 이벤트 카운터와 큐 길이 히스토그램, `/proc/rtx_stats` |

V4(하이브리드) 커널을 ARM64로 빌드하는 예시입니다.

```sh
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- defconfig
scripts/config -e TCP_RTX_HYBRID -e TCP_RTX_CACHE -e TCP_RTX_TAIL \
               --set-val TCP_RTX_RECENT_MAX 16
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- -j"$(nproc)" Image
```

V3는 `-e TCP_RTX_HYBRID`를 빼고 빌드합니다.

### 5.1 비교 실험 재현

`rtx-project/.work/`는 Git에 올라가지 않는 작업 폴더입니다. 저장소를 새로 복제했다면 실험 명령을 실행하기 전에 저장소 루트에서 이 폴더를 먼저 만들어야 합니다. 없으면 `reproduce.sh`가 첫 `mkdir`에서 종료됩니다.

```sh
mkdir -p rtx-project/.work
```

포화 삽입 비교(`saturated-append`)를 실행하는 예시입니다. `/path/to/vfkit`은 내려받은 vfkit 0.6.4 실행 파일 경로입니다.

```sh
bash rtx-project/tests/comparison/reproduce.sh \
  "$PWD/rtx-project/.work/saturated-append-run" /path/to/vfkit saturated-append
```

실험에 쓴 정확한 설정과 자동화 스크립트는 다음 문서에 있습니다.

- ARM64 정확성 시험: [arm64-c-regression-guide.md](rtx-project/docs/arm64-c-regression-guide.md)
- V3·V4 성능 비교 재현: [tests/comparison/README.md](rtx-project/tests/comparison/README.md)
- 기준 모델 시험: [a-hybrid-model-equivalence.md](rtx-project/docs/pr/a-hybrid-model-equivalence.md)

## 6. 검증 결과

자료구조를 바꿔도 TCP 동작이 같은지 세 단계로 확인했습니다.

| 검증 | 방법 | 결과 |
| --- | --- | --- |
| 기준 모델 대조 (A) | 같은 큐 연산을 커널 C 코드와 독립적으로 작성한 Python 모델에 넣고, 버퍼 순서와 트리·리스트 소속 비교. 14개 빌드 구성, 무작위 시드 2,000개 | 약 532만 개 명령에서 불일치 0건. 일부러 넣은 오류 17종 모두 검출 (예: 상한을 한 칸 낮춰 16번째 삽입에서 승격하는 오류) |
| 원본 대비 TCP 시험 (D) | 원본 Linux와 공통 API 커널에서 TCP 시험 16개, 패킷 시험 5개 실행 | 42개 모두 통과 |
| RB와 하이브리드 상태 대조 (B·C·D) | 같은 ACK/SACK 시나리오를 두 커널에서 실행하고 단계별 상태 로그 비교 | 139단계 모두 일치 |
| ACK/SACK 회귀 (C) | 실제 SACK 옵션을 넣은 ACK를 `tcp_ack()`에 넣어 분할·shift·병합·재전송까지 통과. 트리·리스트 경계에 걸친 SACK 병합 포함 | RB 대비 상태 차이 0, KASAN 0건, 해제 후 접근 변이 커널 검출, shift 카운터와 기존 MIB 30/30 일치 |
| 스트레스 (C) | TUN 수신기가 손실·버스트·재정렬·DSACK 생성, 8연결, 2 CPU, 실제 타이머 | RB·HYBRID K=16·K=1 모두 통과 |

### 6.1 제출 전 최종 점검 (2026-12-08, `main` 병합 커밋 `0e82f0133`)

PR #44 병합 뒤 `main`을 새로 복제해서 다시 확인했습니다. PR #44는 실험 코드와 문서 12개 파일만 바꿨고, TCP 커널 본체는 바꾸지 않았습니다.

| 검사 | 결과 |
| --- | --- |
| ARM64 Linux에서 Python 회귀 시험 | 126개 모두 통과 |
| 32 KiB마다 응답을 기다리는 전송과 연속 전송 | 둘 다 통과. 각각 2 MiB 송수신, 응용 수신 확인 64개, SHA-256 일치 |
| 변경된 셸 스크립트 구문, C 시험 코드 스타일 | 통과. C 검사 오류·경고 0개 |
| 새로 복제한 저장소에서 `saturated-append` 실행 | `rtx-project/.work`가 없어 첫 `mkdir`에서 종료. [5.1절](#51-비교-실험-재현)의 `mkdir -p rtx-project/.work`로 해결 |

전송 시험은 ARM64 Linux 컨테이너에서 실행했습니다. 프로젝트의 Linux 5.4.214 커널을 새로 빌드해서 vfkit 성능 측정까지 반복한 것은 아닙니다. 점검 로그는 팀원 로컬 환경에만 보관했습니다.

## 7. 성능 결과

환경: ARM64 가상 머신(vfkit·QEMU), 1 vCPU, 768 MiB. 통계 단위는 독립 부팅 쌍이며, 쌍별 변화율의 중앙값과 bootstrap 95% 신뢰구간을 보고합니다.

전송 시험은 32 KiB를 보낸 뒤 수신 프로그램의 응답을 기다렸다가 다음 묶음을 보내는 방식입니다(4 KiB씩 여덟 번 쓰기). 32 KiB는 OpenSSH SFTP 클라이언트의 기본 버퍼 크기(`sftp -B` 기본값 32,768바이트)에 맞췄습니다. 서버 로그를 한 조각씩 내려받는 상황을 가정한 조건입니다. 비교를 위해 대기 없이 연속으로 보내는 방식도 측정했습니다.

### 7.1 큐 연산 시간 (V4 대비 V3, 항목당 시간 변화)

| 연산 | 변화 | 조건 |
| --- | ---: | --- |
| 빈 큐에 16개 삽입 (0 → 16) | −59% | QEMU 예비 5쌍 |
| 64개 큐에 16개 삽입 (64 → 80) | +2% | QEMU 예비 5쌍 |
| 4개 큐를 오래된 순서로 삭제 (4 → 0) | −26.1% | vfkit 40쌍, 사전 조회 없음 |
| 8개 큐 삭제 (8 → 0) | −12.7% | vfkit 40쌍 |
| 16개 큐 삭제 (16 → 0) | −46.5% | vfkit 40쌍 |
| 64개 큐 삭제 (64 → 0) | −15.6% | vfkit 40쌍 |
| 64개 큐에 32개 삽입 (64 → 96) | +42.0% | vfkit 40쌍 |

리스트 안에서 채우고 비울 때는 크게 빨라졌습니다. 반면 큐가 길어 매번 승격이 일어나는 삽입은 느려졌습니다.

### 7.2 실제 TCP 전송

| 측정 | 결과 |
| --- | --- |
| 32 KiB마다 응답을 기다리는 전송에서 ACK 처리 뒤 큐가 완전히 빈 비율 | 100% (1,943 / 1,943건) |
| 대기 없이 연속 전송할 때 같은 비율 | 62.8% (575 / 915건) |
| 32 KiB 대기 전송의 수신 바이트당 CPU 시간 (V4 대비 V3) | +0.32%, 95% 구간 −0.10% ~ +0.81% (20쌍, 부팅당 19.68 GiB) |

### 7.3 리스트 상한 K 비교

| 비교 | 결과 |
| --- | --- |
| ACK 직전 큐 길이 N ≤ 16인 비율 (무손실, 추가 RTT 20 ms) | 47.4% (N ≤ 4는 8.1%, N ≤ 8은 18.7%) |
| SACK 검색 1회당 평균 방문 노드 | K=4 2.59개, K=16 7.72개 |
| 128 KiB 묶음 전송의 승격 비율 | K=8 15.69% → K=16 6.61% (−9.08%p). 32 KiB 묶음은 두 설정 모두 승격 0회 |
| K=8 대비 K=16 CPU/수신 바이트 (128 KiB 묶음) | +0.69% (95% 구간 −1.15% ~ +1.86%, 10쌍) |
| K=4 대비 K=16 CPU/수신 바이트 | K=4가 +2.2% (95% 구간 −6.0% ~ +3.7%, 5쌍) |

128 KiB 전송에서 트리로 옮기는 버퍼가 줄어 K=16을 유지했습니다.

## 8. 결론과 한계

- 승격 전에 ACK로 비워지는 짧은 큐에서는 큐 연산의 항목당 시간이 줄었습니다 (삽입 약 59%, 삭제 46.5% 단축).
- 하지만 실제 TCP 전송 전체의 CPU 시간은 통계적으로 의미 있게 줄지 않았습니다 (+0.32%, 신뢰구간이 0을 포함). 목표였던 3% 절감은 달성하지 못했습니다. 큐 연산이 TCP 전송 전체 비용에서 차지하는 비중이 작기 때문으로 보입니다.
- 큐가 길게 유지되는 연속 전송에서는 승격 비용 때문에 삽입이 느려질 수 있습니다.
- 그래서 하이브리드는 빌드 옵션으로 제공하고 기본값은 기존 RB 트리로 두었습니다.

한계:

- 모든 측정은 ARM64 가상 머신에서 했습니다. 물리 NIC와 다중 CPU 환경은 측정하지 않았습니다.
- IPv6 패킷 수준 시험은 하지 않았습니다.
- 가상 머신에서 PMU를 쓸 수 없어 CPU 사이클 대신 시간과 CPU tick으로 측정했습니다.
- 큐 삭제 40쌍과 TCP 20쌍 측정은 팀원 환경에서 실행했고, 결과 CSV를 다시 집계해 발표 수치와 대조했습니다. 자세한 내용은 [ack-burst-comparison-pilot.md](rtx-project/docs/pr/ack-burst-comparison-pilot.md)에 있습니다.

## 9. 문서 안내

| 문서 | 내용 |
| --- | --- |
| [design.md](rtx-project/docs/design.md) | 설계, 불변식, 알고리즘, 대안 비교 |
| [MANIFEST.md](rtx-project/docs/MANIFEST.md) | 소스 기준선과 빌드 환경 |
| [A_CORE_IMPLEMENTATION.md](rtx-project/docs/A_CORE_IMPLEMENTATION.md) | A 큐 코어 구현 기록 |
| [B_DOMAIN_IMPLEMENTATION.md](rtx-project/docs/B_DOMAIN_IMPLEMENTATION.md) | B 송신 경로 구현 기록 |
| [C_ACKSACK_IMPLEMENTATION.md](rtx-project/docs/C_ACKSACK_IMPLEMENTATION.md) | C ACK/SACK 구현 기록 |
| [c-callsite-audit.md](rtx-project/docs/c-callsite-audit.md) | ACK/SACK 호출 지점 감사 |
| [testing.md](rtx-project/docs/testing.md) | D 테스트·빌드 재현 절차 |
| [B_D_MEASUREMENT_CONTRACT.md](rtx-project/docs/B_D_MEASUREMENT_CONTRACT.md) | 측정 계약과 판정 기준 |
| [k8-k16-presenter.md](rtx-project/docs/k8-k16-presenter.md) | K=8·16 비교 결과 |
| [docs/pr/](rtx-project/docs/pr/) | PR별 대표 문서 |

### 팀 작업 규칙

- 도메인별로 브랜치를 나누고 PR로 `main`에 합쳤습니다. 커밋 메시지는 `feat|fix|refactor|test|docs|build|chore|perf: 요약` 형식을 따랐습니다.
- PR마다 `rtx-project/docs/pr/`에 대표 문서를 남겼습니다. 문서에는 문제와 범위, 최종 변경, 고려한 대안, 검증 방법과 결과, 증거 위치, 실패와 수정, 남은 작업을 적었습니다.
- 공통 큐 내부 구조는 B·C 호출부에서 직접 다루지 않고 `rtx_*` API로만 접근했습니다.
- 구현을 그대로 반복하는 시험은 쓰지 않고, 시험이 목표 경로에 실제로 도달했는지와 일부러 넣은 오류를 잡는지를 함께 확인했습니다.

## 라이선스

Linux 커널과 같은 GPL-2.0 라이선스를 따릅니다. 자세한 내용은 [COPYING](COPYING)을 보세요.
