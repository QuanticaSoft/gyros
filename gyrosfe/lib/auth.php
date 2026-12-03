<?php
declare(strict_types=1);

function auth_start_session(): void
{
    if (session_status() === PHP_SESSION_NONE) {
        // Ajusta el path si quieres que aplique solo a /gyrosfe
        session_set_cookie_params([
            'lifetime' => 0,
            'path' => '/gyrosfe',
            'secure' => true,      // requiere https
            'httponly' => true,
            'samesite' => 'Lax',
        ]);
        session_start();
    }
}

function auth_require_login(): void
{
    auth_start_session();
    if (empty($_SESSION['user_id'])) {
        // Un fetch sigue la redirección y recibe el HTML del login: los endpoints JSON responden 401
        if (str_starts_with($_SERVER['SCRIPT_NAME'] ?? '', '/gyrosfe/api/')) {
            http_response_code(401);
            header('Content-Type: application/json; charset=utf-8');
            echo json_encode(['ok' => false, 'sesion_expirada' => true, 'error' => 'La sesión expiró; vuelve a iniciar sesión.']);
            exit;
        }
        header('Location: /gyrosfe/ui/login.php');
        exit;
    }
}

function auth_logout(): void
{
    auth_start_session();
    $_SESSION = [];
    if (ini_get("session.use_cookies")) {
        $p = session_get_cookie_params();
        setcookie(session_name(), '', time() - 42000, $p['path'], $p['domain'] ?? '', $p['secure'], $p['httponly']);
    }
    session_destroy();
}

// Los totales globales de la plataforma son información del dueño, no de los operadores
const ESTADISTICAS_EMAILS = ['marco@gmail.com'];

function auth_puede_ver_estadisticas(): bool
{
    auth_start_session();
    $email = strtolower(trim((string) ($_SESSION['email'] ?? '')));
    return in_array($email, ESTADISTICAS_EMAILS, true);
}
