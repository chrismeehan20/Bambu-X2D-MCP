/* Start the installed server as a child of the named Claude Desktop launcher.
   The Python interpreter and script remain part of the user's local installation. */
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t child;

static void pass_on(int sig) {
    if (child > 0) kill((pid_t)child, sig);
}

int main(int argc, char **argv) {
    static const int passed[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT};
    const size_t count = sizeof passed / sizeof *passed;
    char *args[argc + 3];
    args[0] = PYTHON;
    args[1] = "-I";  /* Ignore inherited Python startup settings and the user site. */
    args[2] = SCRIPT;
    for (int i = 1; i < argc; i++) args[i + 2] = argv[i];
    args[argc + 2] = NULL;

    /* Hold these signals until there is a child to pass them to. */
    sigset_t held, before;
    sigemptyset(&held);
    for (size_t i = 0; i < count; i++) sigaddset(&held, passed[i]);
    sigprocmask(SIG_BLOCK, &held, &before);

    posix_spawnattr_t how;
    posix_spawnattr_init(&how);
    posix_spawnattr_setsigmask(&how, &before);
    posix_spawnattr_setsigdefault(&how, &held);
    posix_spawnattr_setflags(&how, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);
    pid_t pid;
    int error = posix_spawn(&pid, PYTHON, NULL, &how, args, environ);
    posix_spawnattr_destroy(&how);
    if (error) {
        fprintf(stderr, "The X2D connector couldn't start %s: %s. Run setup.sh again.\n", PYTHON, strerror(error));
        return 127;
    }
    child = pid;
    struct sigaction act;
    memset(&act, 0, sizeof act);
    act.sa_handler = pass_on;
    sigemptyset(&act.sa_mask);
    for (size_t i = 0; i < count; i++) sigaction(passed[i], &act, NULL);
    sigprocmask(SIG_SETMASK, &before, NULL);

    /* The server owns stdin and stdout now. A copy kept open here could hide that the other side has closed. */
    close(STDIN_FILENO);
    close(STDOUT_FILENO);
    int status;
    while (waitpid(pid, &status, 0) < 0)
        if (errno != EINTR) return 1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
