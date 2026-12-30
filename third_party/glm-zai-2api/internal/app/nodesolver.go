// nodesolver — минтит captcha_verify_param для chat.z.ai через node-солвер.
//
// Зачем: device-token путь (tokens.sqlite + InitCaptchaV3/VerifyCaptchaV3)
// уперся в FRONTEND_CAPTCHA_REQUIRED: сервер требует параметр, собранный
// именно фронтендом (device VM + FeiLin + pe.* байткод). Пересборка параметра
// из device-token даёт F001/F017 — доказано замерами 22.11.
//
// Солвер — из проекта D3-vin/Zcode2Api (Educational Use License, тот же автор,
// что и наш мост). Запускается как отдельный процесс: node solver.js <scene>
// <region> <prefix>, печатает "VERIFY_PARAM=<param>" и выходит с 0.
//
// Ключевая грабля: pe-stall — динамический pe.* байткод Aliyun исполняется не
// всегда (наблюдено ~30-40% прогонов). Это НЕ поломка: автор апстрима прямо
// пишет "pe-stall on the first run is normal lifecycle, not failure" и делает
// retry. Замер 22.11: без retry 1/3, с retry 10/10 успешных минтов.
package app

import (
	"bufio"
	"context"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// captchaSceneID / region / prefix берутся из живого бандла chat.z.ai
	// (assets/captcha-*.js, проверено 22.11.2026): get SCENE_ID() возвращает
	// "didk33e0" для хоста chat.z.ai, иначе "xswyjefn".
	nodeSolverScene  = "didk33e0"
	nodeSolverRegion = "sgp"
	nodeSolverPrefix = "no8xfe"

	// nodeSolverRetries — сколько процессов запускать на один минт. pe-stall
	// лечится именно повтором. Замер 22.11 на 12 прогонах: p(успех)=0.833,
	// стрики stall'ов до 2. 8 попыток дают P(полный провал)=(1-0.833)^8≈9e-7;
	// 5 попыток давали 1.3e-4 — и на этой границе мы реально поймали FAIL,
	// поэтому запас поднят.
	nodeSolverRetries = 8

	// nodeSolverRetryDelay — пауза между попытками. Без неё 8 процессов
	// молотят edge подряд (наблюдали 5 stall'ов кряду за 45 с) и, похоже,
	// сами провоцируют троттлинг. Пауза даёт Aliyun сменить pe-байткод.
	nodeSolverRetryDelay = 700 * time.Millisecond

	// nodeSolverTimeout — один процесс солвера. Успех укладывается в 3.5-4.5s,
	// stall обрывается на ~9s, поэтому 90s — щедрый потолок, не узкое место.
	nodeSolverTimeout = 90 * time.Second

	// Prefetch pool: minting takes 4-9s per attempt (pe-stall) and used to run
	// inline on every chat request, adding 5-30s before the first token.
	// A background worker keeps freshly minted params ready (2 while requests
	// are active, 1 warm when idle) so requests grab one instantly.
	// nodeSolverPoolTTL — a minted captcha_verify_param is accepted by z.ai
	// only briefly (measured: ~66s old worked, ~91-95s old → "Captcha
	// verification failed"), so pooled params expire after ZAI_SOLVER_POOL_TTL
	// seconds (default 40) and stale ones are dropped instead of served.
) // (pool TTL is a per-instance field: ZAI_SOLVER_POOL_TTL, default 40s)

type pooledParam struct {
	value string
	at    time.Time
}

// NodeSolver минтит verify-параметры, запуская node-процесс.
type NodeSolver struct {
	dir      string        // каталог с solver.js и node_modules
	nodeBin  string        // путь к node
	sem      chan struct{} // ограничитель параллельных минтов
	next     atomic.Uint32
	workers  int
	poolCap  int
	poolTTL  time.Duration
	idleMint time.Duration

	prefetchOnce sync.Once
	lastUse      atomic.Int64 // unix nanos of the last Solve call
	poolMu       sync.Mutex
	pool         []pooledParam
	prefetched   atomic.Int64
	poolHits     atomic.Int64
}

func newNodeSolver(dir string) *NodeSolver {
	nodeBin := "node"
	if p, err := exec.LookPath("node"); err == nil {
		nodeBin = p
	} else if _, statErr := os.Stat("/usr/bin/node"); statErr == nil {
		nodeBin = "/usr/bin/node"
	}
	// ZAI_SOLVER_WORKERS / ZAI_SOLVER_POOL tune concurrency: workers = max
	// simultaneous node solver processes (1 prefetch + N-1 foreground), pool =
	// how many pre-minted captcha params are kept ready for bursts.
	workers := envIntOr("ZAI_SOLVER_WORKERS", 3)
	if workers > 6 {
		workers = 6
	}
	poolCap := envIntOr("ZAI_SOLVER_POOL", workers+1)
	ttl := time.Duration(envIntOr("ZAI_SOLVER_POOL_TTL", 40)) * time.Second
	idle := time.Duration(envIntOr("ZAI_SOLVER_IDLE_MINT", 20)) * time.Second
	return &NodeSolver{dir: dir, nodeBin: nodeBin, sem: make(chan struct{}, workers), workers: workers,
		poolCap: poolCap, poolTTL: ttl, idleMint: idle}
}

// Available сообщает, пригоден ли солвер: есть node, solver.js и зависимости.
func (n *NodeSolver) Available() bool {
	if n == nil || n.dir == "" {
		return false
	}
	if _, err := os.Stat(filepath.Join(n.dir, "solver.js")); err != nil {
		return false
	}
	if _, err := os.Stat(filepath.Join(n.dir, "node_modules", "happy-dom")); err != nil {
		return false
	}
	if _, err := exec.LookPath(n.nodeBin); err != nil && n.nodeBin == "node" {
		return false
	}
	return true
}

// cacheDir разводит CDN-кэш по воркерам: параллельные процессы в одном
// каталоге гоняются за запись/вытеснение и падают exit-1 (грабля апстрима).
func (n *NodeSolver) cacheDir() string {
	if n.workers <= 1 {
		return ""
	}
	i := int(n.next.Add(1)-1) % n.workers
	return filepath.Join(n.dir, "cdn-cache", fmt.Sprintf("w%d", i))
}

// prunePoolLocked drops expired params (caller holds poolMu).
func (n *NodeSolver) prunePoolLocked(now time.Time) {
	if len(n.pool) == 0 {
		return
	}
	ttl := n.poolTTL
	if ttl <= 0 {
		ttl = 40 * time.Second
	}
	kept := n.pool[:0]
	for _, it := range n.pool {
		if now.Sub(it.at) <= ttl {
			kept = append(kept, it)
		}
	}
	n.pool = kept
}

// takePooled pops the NEWEST fresh pre-minted param (maximum remaining
// validity), or reports false.
func (n *NodeSolver) takePooled() (string, bool) {
	n.poolMu.Lock()
	defer n.poolMu.Unlock()
	n.prunePoolLocked(time.Now())
	if len(n.pool) == 0 {
		return "", false
	}
	it := n.pool[len(n.pool)-1]
	n.pool = n.pool[:len(n.pool)-1]
	n.poolHits.Add(1)
	return it.value, true
}

// startPrefetch launches the background minting worker once.
func (n *NodeSolver) startPrefetch() {
	n.prefetchOnce.Do(func() {
		go n.prefetchLoop()
	})
}

// prefetchLoop keeps the captcha pool topped up: 2 fresh params while chat
// requests are active (a Solve happened within the last 90s), 1 warm param
// when idle (refreshed only once it is older than nodeSolverIdleMint).
func (n *NodeSolver) prefetchLoop() {
	time.Sleep(500 * time.Millisecond) // let startup settle
	for {
		now := time.Now()
		active := now.UnixNano()-n.lastUse.Load() < int64(90*time.Second)
		// While a reused captcha param is still fresh, no mint is needed.
		if cachedCaptchaParam() != "" {
			time.Sleep(500 * time.Millisecond)
			continue
		}

		n.poolMu.Lock()
		n.prunePoolLocked(now)
		cnt := len(n.pool)
		oldest := time.Duration(0)
		if cnt > 0 {
			oldest = now.Sub(n.pool[0].at)
		}
		n.poolMu.Unlock()

		limit := 1
		if active {
			limit = n.poolCap
		}
		need := cnt < limit
		if need && !active && cnt >= 1 && oldest < n.idleMint {
			need = false // keep the warm param a bit longer when idle
		}
		if !need {
			time.Sleep(200 * time.Millisecond)
			continue
		}

		// At most one background mint; leave the second semaphore slot for
		// foreground solves during bursts.
		select {
		case n.sem <- struct{}{}:
		default:
			time.Sleep(200 * time.Millisecond)
			continue
		}
		cache := n.cacheDir()
		if cache != "" {
			_ = os.MkdirAll(cache, 0o755)
		}
		ctx, cancel := context.WithTimeout(context.Background(), nodeSolverTimeout)
		param, err := n.solveOnce(ctx, cache)
		cancel()
		<-n.sem
		if err != nil || param == "" {
			if err == nil {
				err = fmt.Errorf("пустой VERIFY_PARAM")
			}
			log.Printf("[Captcha] prefetch: %v", err)
			time.Sleep(nodeSolverRetryDelay)
			continue
		}
		n.poolMu.Lock()
		n.pool = append(n.pool, pooledParam{value: param, at: time.Now()})
		if len(n.pool) > n.poolCap {
			n.pool = n.pool[len(n.pool)-n.poolCap:]
		}
		pc := len(n.pool)
		n.poolMu.Unlock()
		n.prefetched.Add(1)
		log.Printf("[Captcha] prefetch: param %d байт готов (pool=%d/%d, active=%v)", len(param), pc, n.poolCap, active)
	}
}

// Solve возвращает свежий captcha_verify_param или ошибку.
// Минт сериализован семафором; retry внутри покрывает pe-stall.
func (n *NodeSolver) Solve(ctx context.Context) (string, error) {
	if !n.Available() {
		return "", fmt.Errorf("node solver недоступен: нужен node + %s/solver.js + node_modules", n.dir)
	}
	n.lastUse.Store(time.Now().UnixNano())
	n.startPrefetch()

	// Fast path: a freshly pre-minted param is waiting.
	if param, ok := n.takePooled(); ok {
		log.Printf("[Captcha] node-solver: param из prefetch-пула (hits=%d prefetched=%d)", n.poolHits.Load(), n.prefetched.Load())
		return param, nil
	}

	// Wait for a mint slot while watching the pool — a finishing background
	// mint can satisfy this request before we acquire the semaphore.
	acquired := false
	for !acquired {
		select {
		case n.sem <- struct{}{}:
			acquired = true
		case <-time.After(120 * time.Millisecond):
			if param, ok := n.takePooled(); ok {
				log.Printf("[Captcha] node-solver: param из prefetch-пула (hits=%d prefetched=%d)", n.poolHits.Load(), n.prefetched.Load())
				return param, nil
			}
			if ctx.Err() != nil {
				return "", ctx.Err()
			}
		case <-ctx.Done():
			return "", ctx.Err()
		}
	}
	defer func() { <-n.sem }()
	if param, ok := n.takePooled(); ok {
		log.Printf("[Captcha] node-solver: param из prefetch-пула (hits=%d prefetched=%d)", n.poolHits.Load(), n.prefetched.Load())
		return param, nil
	}

	cache := n.cacheDir()
	if cache != "" {
		_ = os.MkdirAll(cache, 0o755)
	}

	var lastErr error
	for attempt := 1; attempt <= nodeSolverRetries; attempt++ {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		param, err := n.solveOnce(ctx, cache)
		if err == nil && param != "" {
			log.Printf("[Captcha] node-solver: param %d байт (попытка %d/%d)",
				len(param), attempt, nodeSolverRetries)
			return param, nil
		}
		if err == nil {
			err = fmt.Errorf("пустой VERIFY_PARAM")
		}
		lastErr = err
		log.Printf("[Captcha] node-solver попытка %d/%d: %v", attempt, nodeSolverRetries, err)
		if attempt < nodeSolverRetries {
			select {
			case <-time.After(nodeSolverRetryDelay):
			case <-ctx.Done():
				return "", ctx.Err()
			}
		}
	}
	return "", fmt.Errorf("все %d попыток солвера провалились: %w", nodeSolverRetries, lastErr)
}

// solveOnce запускает один процесс солвера и читает VERIFY_PARAM из stdout.
func (n *NodeSolver) solveOnce(ctx context.Context, cache string) (string, error) {
	runCtx, cancel := context.WithTimeout(ctx, nodeSolverTimeout)
	defer cancel()

	cmd := exec.CommandContext(runCtx, n.nodeBin,
		filepath.Join(n.dir, "solver.js"),
		nodeSolverScene, nodeSolverRegion, nodeSolverPrefix)
	cmd.Dir = n.dir
	// Прокси-переменные хоста вычищаем: солвер должен ходить напрямую, иначе
	// геолокация/egress не совпадут с теми, для которых минтится параметр.
	env := make([]string, 0, len(os.Environ())+1)
	for _, kv := range os.Environ() {
		k := strings.SplitN(kv, "=", 2)[0]
		switch k {
		case "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy":
			continue
		}
		env = append(env, kv)
	}
	if cache != "" {
		env = append(env, "CAPTCHA_CDN_CACHE="+cache)
	}
	cmd.Env = env

	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return "", fmt.Errorf("stdout pipe: %w", err)
	}
	cmd.Stderr = nil // солвер много шумит в stderr — не засоряем лог моста

	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("запуск солвера: %w", err)
	}

	var param string
	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 0, 64*1024), 1<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if v, ok := strings.CutPrefix(line, "VERIFY_PARAM="); ok {
			param = strings.TrimSpace(v)
		}
	}
	werr := cmd.Wait()

	if param != "" {
		return param, nil // param важнее кода выхода
	}
	if runCtx.Err() != nil {
		return "", fmt.Errorf("таймаут солвера (%s)", nodeSolverTimeout)
	}
	if werr != nil {
		return "", fmt.Errorf("солвер вышел: %w", werr)
	}
	return "", fmt.Errorf("солвер не выдал VERIFY_PARAM (pe-stall)")
}

// ProbeNodeSolver — диагностическая точка входа для cmd/probe-solver:
// минтит параметр тем же кодом, что и прод, без поднятия сервера.
func ProbeNodeSolver() (string, error) {
	s := getNodeSolver()
	if s == nil {
		return "", fmt.Errorf("солвер не сконфигурирован")
	}
	return s.Solve(context.Background())
}

var (
	solverMu   sync.Mutex
	solverInst *NodeSolver
)

// getNodeSolver возвращает общий экземпляр солвера (nil, если не настроен).
// Каталог задается ZAI_NODE_SOLVER_DIR; по умолчанию — captcha_node рядом с бинарником.
func getNodeSolver() *NodeSolver {
	solverMu.Lock()
	defer solverMu.Unlock()
	if solverInst != nil {
		return solverInst
	}
	dir := os.Getenv("ZAI_NODE_SOLVER_DIR")
	if dir == "" {
		if exe, err := os.Executable(); err == nil {
			dir = filepath.Join(filepath.Dir(filepath.Dir(exe)), "captcha_node")
		}
	}
	if dir == "" {
		return nil
	}
	s := newNodeSolver(dir)
	solverInst = s
	if s.Available() {
		log.Printf("[Captcha] node-solver готов: %s (node=%s)", dir, s.nodeBin)
		s.startPrefetch()
	} else {
		log.Printf("[Captcha] node-solver НЕ готов: %s (нет solver.js/node_modules/node)", dir)
	}
	return s
}
