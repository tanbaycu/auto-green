"""Pure-Python linear algebra, spectral decomposition, weekly PCA, and Halton QMC."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

Matrix = list[list[float]]
Vector = list[float]

HALTON_PRIMES: tuple[int, ...] = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)


def dot(u: Sequence[float], v: Sequence[float]) -> float:
    """Compute inner product <u, v>."""
    if len(u) != len(v):
        raise ValueError(f"Vector length mismatch: {len(u)} vs {len(v)}")
    return math.fsum(a * b for a, b in zip(u, v))


def vec_norm(v: Sequence[float]) -> float:
    """Euclidean L2 norm ||v||_2."""
    return math.sqrt(math.fsum(x * x for x in v))


def mat_identity(n: int) -> Matrix:
    """Return n x n identity matrix."""
    return [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]


def mat_transpose(A: Sequence[Sequence[float]]) -> Matrix:
    """Return matrix transpose A^T."""
    if not A:
        return []
    rows = len(A)
    cols = len(A[0])
    return [[float(A[r][c]) for r in range(rows)] for c in range(cols)]


def mat_mul(A: Sequence[Sequence[float]], B: Sequence[Sequence[float]]) -> Matrix:
    """Compute dense matrix product A @ B."""
    if not A or not B:
        return []
    m = len(A)
    k = len(A[0])
    if len(B) != k:
        raise ValueError(f"Matrix dimension mismatch: ({m}x{k}) @ ({len(B)}x{len(B[0])})")
    n = len(B[0])
    BT = mat_transpose(B)
    out: Matrix = []
    for i in range(m):
        row_a = A[i]
        out.append([math.fsum(row_a[t] * BT[j][t] for t in range(k)) for j in range(n)])
    return out


def mat_vec_mul(A: Sequence[Sequence[float]], v: Sequence[float]) -> Vector:
    """Compute matrix-vector product A @ v."""
    if not A:
        return []
    if len(A[0]) != len(v):
        raise ValueError(f"Dimension mismatch: matrix cols {len(A[0])} vs vector len {len(v)}")
    return [math.fsum(a_ij * v_j for a_ij, v_j in zip(row, v)) for row in A]


def mat_add_ridge(
    A: Sequence[Sequence[float]],
    lam: float,
    skip_first: bool = False,
) -> Matrix:
    """Return A + lam * I (optionally leaving index 0 unpenalized for bias)."""
    n = len(A)
    out = [[float(val) for val in row] for row in A]
    start = 1 if skip_first else 0
    for i in range(start, n):
        out[i][i] += lam
    return out


def mat_power(A: Sequence[Sequence[float]], k: int) -> Matrix:
    """Compute square matrix power A^k in O(d^3 log k) via binary exponentiation."""
    n = len(A)
    if n == 0:
        return []
    if len(A[0]) != n:
        raise ValueError("Matrix power requires a square matrix")
    if k < 0:
        raise ValueError("Exponent k must be non-negative")
    result = mat_identity(n)
    base = [[float(v) for v in row] for row in A]
    exp = k
    while exp > 0:
        if exp & 1:
            result = mat_mul(result, base)
        exp >>= 1
        if exp > 0:
            base = mat_mul(base, base)
    return result


def frobenius_norm(A: Sequence[Sequence[float]]) -> float:
    """Frobenius norm ||A||_F."""
    return math.sqrt(math.fsum(val * val for row in A for val in row))


def mat_trace(A: Sequence[Sequence[float]]) -> float:
    """Matrix trace tr(A)."""
    return math.fsum(A[i][i] for i in range(min(len(A), len(A[0]) if A else 0)))


def solve_linear_system(
    A: Sequence[Sequence[float]],
    b: Sequence[float],
    stabilize: bool = True,
) -> Vector:
    """Solve A x = b using Gaussian elimination with scaled partial pivoting."""
    n = len(A)
    if n == 0:
        return []
    if len(b) != n:
        raise ValueError(f"Dimension mismatch: A is {n}x{n}, b has len {len(b)}")

    def _solve_once(mat: Matrix, rhs: Vector) -> Vector | None:
        aug = [row[:] + [rhs[i]] for i, row in enumerate(mat)]
        scales = [max((abs(v) for v in row), default=0.0) for row in mat]

        for col in range(n):
            pivot_row = col
            best_ratio = -1.0
            for r in range(col, n):
                s = scales[r] if scales[r] > 1e-18 else 1.0
                ratio = abs(aug[r][col]) / s
                if ratio > best_ratio:
                    best_ratio = ratio
                    pivot_row = r

            if abs(aug[pivot_row][col]) < 1e-14:
                return None

            if pivot_row != col:
                aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
                scales[col], scales[pivot_row] = scales[pivot_row], scales[col]

            pivot = aug[col][col]
            for r in range(col + 1, n):
                factor = aug[r][col] / pivot
                if factor == 0.0:
                    continue
                aug[r][col] = 0.0
                for c in range(col + 1, n + 1):
                    aug[r][c] -= factor * aug[col][c]

        x = [0.0] * n
        for i in range(n - 1, -1, -1):
            acc = aug[i][n] - math.fsum(aug[i][j] * x[j] for j in range(i + 1, n))
            x[i] = acc / aug[i][i]
        return x

    base_mat = [[float(v) for v in row] for row in A]
    base_rhs = [float(v) for v in b]
    sol = _solve_once(base_mat, base_rhs)
    if sol is not None:
        return sol

    if not stabilize:
        raise ValueError("Linear system is singular")

    for eps in (1e-12, 1e-9, 1e-6):
        reg = mat_add_ridge(base_mat, eps, skip_first=False)
        sol = _solve_once(reg, base_rhs)
        if sol is not None:
            return sol

    raise ValueError("Linear system could not be stabilized")


def _orthogonalize(v: Vector, basis: Sequence[Vector]) -> Vector:
    out = v[:]
    for b in basis:
        proj = dot(out, b)
        out = [x - proj * y for x, y in zip(out, b)]
    return out


def power_iteration_symmetric(
    A: Sequence[Sequence[float]],
    max_iter: int = 300,
    tol: float = 1e-11,
    orthogonal_to: Sequence[Vector] = (),
) -> tuple[float, Vector]:
    """Compute dominant eigenpair (lambda, v) of symmetric matrix A."""
    n = len(A)
    if n == 0:
        return 0.0, []

    # Try deterministic non-degenerate seeds in case one is orthogonal to top eigenvector.
    v: Vector = [0.0] * n
    norm_v = 0.0
    for seed_idx in range(n):
        cand = [math.sin((i + 1) * (seed_idx + 1.37)) + 0.5 for i in range(n)]
        cand = _orthogonalize(cand, orthogonal_to)
        cand_norm = vec_norm(cand)
        if cand_norm > 1e-12:
            w = mat_vec_mul(A, [x / cand_norm for x in cand])
            w = _orthogonalize(w, orthogonal_to)
            if vec_norm(w) > 1e-12:
                v = [x / cand_norm for x in cand]
                norm_v = 1.0
                break
    if norm_v == 0.0:
        # Fallback unit vector orthogonal to existing basis
        for i in range(n):
            e = [1.0 if j == i else 0.0 for j in range(n)]
            e = _orthogonalize(e, orthogonal_to)
            en = vec_norm(e)
            if en > 1e-12:
                v = [x / en for x in e]
                break
        return 0.0, v

    lam = 0.0
    for _ in range(max_iter):
        w = mat_vec_mul(A, v)
        w = _orthogonalize(w, orthogonal_to)
        wn = vec_norm(w)
        if wn < 1e-14:
            return 0.0, v
        v_next = [x / wn for x in w]
        lam_next = dot(v_next, mat_vec_mul(A, v_next))
        # Check convergence invariant to sign flip
        diff_pos = vec_norm([a - b for a, b in zip(v_next, v)])
        diff_neg = vec_norm([a + b for a, b in zip(v_next, v)])
        v = v_next
        if abs(lam_next - lam) < tol and min(diff_pos, diff_neg) < tol:
            lam = lam_next
            break
        lam = lam_next

    # Canonical sign: largest magnitude element positive
    max_idx = max(range(n), key=lambda idx: abs(v[idx]))
    if v[max_idx] < 0.0:
        v = [-x for x in v]
    return lam, v


def top_k_eigen_symmetric(
    A: Sequence[Sequence[float]],
    k: int = 2,
    max_iter: int = 300,
    tol: float = 1e-11,
) -> list[tuple[float, Vector]]:
    """Extract top-k eigenpairs of symmetric A via Power Iteration + Hotelling Deflation."""
    n = len(A)
    k = min(k, n)
    work = [[float(x) for x in row] for row in A]
    pairs: list[tuple[float, Vector]] = []
    basis: list[Vector] = []

    for _ in range(k):
        lam, vec = power_iteration_symmetric(
            work,
            max_iter=max_iter,
            tol=tol,
            orthogonal_to=basis,
        )
        pairs.append((lam, vec))
        basis.append(vec)
        # Hotelling deflation: A <- A - lam * v v^T
        for i in range(n):
            vi = vec[i]
            for j in range(n):
                work[i][j] -= lam * vi * vec[j]

    return pairs


@dataclass(frozen=True)
class WeeklyPCAResult:
    """2D linear PCA projection of weekly 7-day activity vectors."""

    weeks_count: int
    weekday_means: tuple[float, ...]
    weekday_stds: tuple[float, ...]
    covariance_matrix: Matrix
    eigenvalues: tuple[float, float]
    pc1_loadings: tuple[float, ...]
    pc2_loadings: tuple[float, ...]
    explained_variance_ratio: tuple[float, float]
    projected_weeks: tuple[tuple[float, float], ...]


def weekly_pca_projection(
    daily_counts: Sequence[float],
    weekdays_mon0: Sequence[int] | None = None,
) -> WeeklyPCAResult:
    """Embed daily counts into W x 7 Monday..Sunday matrix and compute 2D PCA."""
    rows: list[list[float]] = []

    if weekdays_mon0 is not None and len(weekdays_mon0) == len(daily_counts):
        current_week: list[float | None] = [None] * 7
        for val, wd in zip(daily_counts, weekdays_mon0):
            wd_idx = int(wd) % 7
            if wd_idx == 0 and any(x is not None for x in current_week):
                if all(x is not None for x in current_week):
                    rows.append([float(x) for x in current_week if x is not None])
                current_week = [None] * 7
            current_week[wd_idx] = float(val)
        if all(x is not None for x in current_week):
            rows.append([float(x) for x in current_week if x is not None])

    if len(rows) < 2:
        # Fallback: sequential non-overlapping 7-day windows
        rows = []
        full_weeks = len(daily_counts) // 7
        for w in range(full_weeks):
            chunk = [float(x) for x in daily_counts[w * 7 : (w + 1) * 7]]
            rows.append(chunk)

    if not rows:
        zero7 = tuple(0.0 for _ in range(7))
        return WeeklyPCAResult(
            weeks_count=0,
            weekday_means=zero7,
            weekday_stds=zero7,
            covariance_matrix=[[0.0] * 7 for _ in range(7)],
            eigenvalues=(0.0, 0.0),
            pc1_loadings=(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            pc2_loadings=(0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            explained_variance_ratio=(0.0, 0.0),
            projected_weeks=(),
        )

    w_count = len(rows)
    means = [math.fsum(row[c] for row in rows) / w_count for c in range(7)]
    centered = [[row[c] - means[c] for c in range(7)] for row in rows]
    denom = max(1, w_count - 1)
    stds = [
        math.sqrt(math.fsum(c_row[c] * c_row[c] for c_row in centered) / denom)
        for c in range(7)
    ]

    ct = mat_transpose(centered)
    cov_raw = mat_mul(ct, centered)
    cov = [[val / denom for val in row] for row in cov_raw]

    eigenpairs = top_k_eigen_symmetric(cov, k=2)
    lam1, v1 = eigenpairs[0]
    lam2, v2 = eigenpairs[1] if len(eigenpairs) > 1 else (0.0, [0.0] * 7)
    lam1 = max(0.0, lam1)
    lam2 = max(0.0, lam2)

    total_var = max(1e-12, mat_trace(cov))
    evr = (min(1.0, lam1 / total_var), min(1.0, lam2 / total_var))

    projected = tuple((dot(c_row, v1), dot(c_row, v2)) for c_row in centered)
    return WeeklyPCAResult(
        weeks_count=w_count,
        weekday_means=tuple(means),
        weekday_stds=tuple(stds),
        covariance_matrix=cov,
        eigenvalues=(lam1, lam2),
        pc1_loadings=tuple(v1),
        pc2_loadings=tuple(v2),
        explained_variance_ratio=evr,
        projected_weeks=projected,
    )


def halton_sequence(index: int, base: int) -> float:
    """Return 1-indexed radical inverse in prime base strictly within (0, 1)."""
    if index <= 0:
        raise ValueError("Halton index must be >= 1")
    if base < 2:
        raise ValueError("Halton base must be >= 2")
    f = 1.0
    r = 0.0
    i = index
    while i > 0:
        f /= base
        r += f * (i % base)
        i //= base
    return min(max(r, 1e-12), 1.0 - 1e-12)


def halton_point(index: int, dims: int) -> tuple[float, ...]:
    """Return dims-dimensional Halton low-discrepancy vector in (0, 1)^dims."""
    if dims > len(HALTON_PRIMES):
        raise ValueError(f"Unsupported Halton dimension {dims} > {len(HALTON_PRIMES)}")
    return tuple(halton_sequence(index, HALTON_PRIMES[d]) for d in range(dims))
