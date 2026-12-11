# 개인 식단·건강 기록

새 대화에서 `diet_get_context`를 호출하면 소유자의 프로필, 유효 목표, 최근 식사·활동·음주, 기기별 체중 추세와 운동 제한을 한 번에 읽는다. 일반 사용은 주간 구내식당 계획을 저장하고, 실제 먹은 음식은 별도의 식사로 등록하는 흐름이다. 기록에 문제가 있으면 식사나 측정 ID와 현재 revision으로 정정한다. 정확한 필드와 단위는 활성화된 MCP의 `tools/list` 및 `src/diet_assets.py`에 있다.

## 운영자가 준비할 항목

1. 기존 Portal이 **각 요청에 대해 로그인한 최종 사용자**의 Cloudflare Access 앱 JWT를 `Cf-Access-Jwt-Assertion` 헤더로 전달하는지 격리 환경에서 확인한다. 등록 소유자와 다른 사람의 계정으로 같은 도구를 호출해 각각 성공·거부를 확인한다. 단일 공유 계정으로 모든 호출을 대리하는 경로에서는 활성화할 수 없다. 토큰·이메일·건강 기록은 로그에 출력하지 않는다.
2. 운영자 설정 JSON에 아래 키를 지정한다. 실제 값은 배포 환경의 보호된 파일에만 둔다. 데이터 디렉터리와 설정/키 디렉터리는 별도로 만든다. Native는 보호된 ProgramData 하위, 컨테이너는 개인 SQLite 전용 영속 볼륨을 데이터 **디렉터리 전체**에 마운트한다. 기존 관리 SQLite 및 Oracle 연결과 분리한다.
3. 저장 장치의 암호화와 OS 권한을 확인한다. POSIX 쓰기 경로는 개인 디렉터리 0700, 비밀 파일 0600으로 준비한다. Windows에서는 운영자·서비스 계정의 필요한 권한만 부여하고 하위 파일에도 상속한다. 백업 키는 운영자 전용으로 분리한다. 활성 DB, WAL, SHM 파일은 저장 장치 암호화의 보호를 받도록 배치한다.
4. `LKH_DIET_CONFIG`에 보호된 설정의 절대 경로를, `LKH_DIET_ENABLED`에 `1`을 지정한다. 초기화와 서비스 적용은 운영자 승인 시점에 수행한다. 기본 서버에는 기존 도구만 노출된다.

| 설정 JSON 키 | 값 |
|---|---|
| database | 개인 SQLite 파일의 절대 경로. 상위 디렉터리를 먼저 준비 |
| issuer | 검증할 Access 팀 HTTPS origin |
| audience | 해당 Access 앱에 할당된 AUD |
| subject | 명시적으로 허용할 최종 사용자의 검증된 sub |
| jwks_file | 신뢰 설정의 절대 경로. Access의 인증서 엔드포인트에서 받은 JWKS의 keys 배열을 포함한 JSON. 운영자가 키 순환 시 안전하게 교체 |
| signing_key_file | 커서·승인 영수증 서명용 독립 난수 32바이트 이상의 Base64 파일. 서비스·승인 콘솔이 동일한 키 사용 |

도구는 신뢰 설정에서 지정한 issuer·audience, RS256 서명과 kid, exp·iat, 개인 앱 클레임, 사전 등록 subject를 확인한다. 네트워크 키 조회는 요청 경로에서 수행하지 않는다. 키 순환 때는 유효한 기존·새 공개키를 함께 배포한다. [Cloudflare Access JWT 검증](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)

## 초기화와 백업

아래 명령은 운영자가 보호된 환경에서 수행한다. Python 환경에 `requirements/runtime.txt`를 설치하고 `PYTHONPATH`를 저장소의 `src` 절대 경로로 설정한다. Windows 예시는 PowerShell 기준이다.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python -m diet_storage_admin init
python -m diet_storage_admin backup --archive <새-암호화-백업-절대경로> --key-file <백업-키-절대경로>
python -m diet_storage_admin restore --archive <백업-절대경로> --key-file <백업-키-절대경로> --target <새-복구-사본-절대경로>
```

백업 키는 서비스 서명 키와 다른 별도의 32바이트 난수를 Base64로 보관한다. SQLite 백업 API로 얻은 스냅샷을 AES-256-GCM으로 보호하며 현재 한도는 256 MiB다. 복구는 새 경로에서 무결성·외래키·소유자·리비전·영수증을 확인한다. 교체 전 격리 사본의 일별 합계·표본 수를 원본과 대조한다. 서비스 재시작이나 자동 배포가 데이터베이스를 생성하거나 기존 파일을 덮어쓰는 절차는 없다.

## 기록과 통계

- 쓰기에는 재전송할 때 유지할 `request_key`를 사용한다. 새 사건의 `source`와 `source_key`도 안정적으로 유지한다. 정정에는 기존 ID와 `expected_revision`을 사용한다. 음식 전체를 교체하는 정정에는 유지할 음식 항목도 함께 보낸다.
- 시각은 명시적 오프셋과 함께 입력하며 저장은 UTC, 날짜별 집계는 한국 시각 기준이다. 날짜만 알려진 식사에는 시각을 생략할 수 있다. 기기별 체성분 계열은 각각 유지된다.
- `food_kcal`는 알코올을 제외한 실제 섭취분이다. 알코올 열량은 `alcohol.kcal`로 한 번 더한다. 비음주가 확인된 음식은 `alcohol: null`, 음주 여부 미확인은 필드 생략이다. 예정 메뉴는 섭취 합계에서 제외한다.
- `known_n / eligible_n`과 `partial`을 수치 옆에 표시한다. 주간·월간 평균은 해당 영양소가 확인된 기록일을 분모로 삼는다. 총소비가 있는 날의 수지는 총섭취량에서 일일 총소비량을 뺀 값이다. 운동 열량을 여기에 더하지 않는다.
- 목록의 기본 페이지는 30, 최대 100건이다. 컨텍스트는 기본 7일 기록과 30일 추세를 요약한다. 구간 요약은 전체 표본을 사용하고, 원문이 잘린 항목은 반환 건수와 전체 건수로 표시한다. 상세 조회를 이어갈 때는 도구가 반환한 커서를 사용한다.

## 기존 대화 이전

1. 원본 대화에서 구조화한 `{"schema_version":1,"records":[...]}`를 준비한다. 행은 종류, 안정적인 출처·출처 키, 해당 형태의 data를 가진다. 정정은 기존 revision을 지정한다. 한번에 최대 100행, 요청은 최대 1 MiB다.
2. `diet_import_records(mode="dry_run", batch=...)`로 신규·중복·정정·오류와 영향 날짜를 검토한다. DB가 아직 없어도 예행연습할 수 있다. 오류가 있는 행은 위치와 코드로 표시한다.
3. 해당 소유자의 보호된 운영자 터미널에서 `python -m diet_exchange <배치.json>`을 실행한다. 미리보기 토큰과 이번 요청 키를 입력하고 표시된 날짜와 건수를 확인한 뒤 화면의 확인 문구를 입력한다. 승인 참조는 이 소유자·배치·토큰·요청 키에 묶인다. 배치 파일도 건강 정보이므로 보호된 로컬 경로에서만 관리한다.
4. 같은 batch·preview_token·request_key와 발급된 approval_ref로 `mode="apply"`를 호출한다. 5분 만료 또는 중간 수정 시 미리보기부터 다시 시작한다. 동일 요청 재전송은 최초 결과를 반환한다. 반영 전후 자료를 확인하려면 영향 날짜별 요약과 `diet_export_records` 결과를 조회한다. JSON 내보내기는 현재 논리 레코드 교환용이며 수정 이력 전체는 암호화 DB 백업으로 복구한다.

## 검증

```powershell
python -m unittest discover -s tests -t . -p "test_diet*.py" -v
python deploy/test_diet_compose.py --context <검증용-Docker-context>
```

Compose 시험은 커밋된 소스와 허용된 파일만 빌드 컨텍스트에 담아 독립 프로젝트와 전용 볼륨을 생성한다. 통상 서버 진입점에서 합성 식사를 등록하고 같은 컨테이너 재시작 후와 새 컨테이너로 교체한 후 각각 MCP로 조회한다. 테스트 후 해당 프로젝트의 자원만 정리한다. 실제 Portal 등록·소유자 전달과 운영 배포는 별도 환경에서 확인한다.
