/* The program inside SpectrumDeck.app. It runs Python inside itself instead of starting another program, so that macOS sees
   SpectrumDeck, with its own name, icon and permissions. PREFIX comes from make-app.sh. */
#include <Python.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>

int main(int argc, char **argv) {
    char me[PATH_MAX], real[PATH_MAX], res[PATH_MAX], python[PATH_MAX];
    uint32_t n = sizeof me;
    if (_NSGetExecutablePath(me, &n) || !realpath(me, real)) return 1;
    snprintf(res, sizeof res, "%s/../Resources", dirname(real));
    if (!realpath(res, me)) return 1;
    snprintf(python, sizeof python, "%s/venv/bin/python3", me);
    setenv("PYTHONPATH", me, 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);          /* nothing inside a signed app may change */
    setenv("OPENBLAS_NUM_THREADS", "1", 1);
    PyConfig c;
    PyConfig_InitPythonConfig(&c);
    PyStatus s = PyConfig_SetBytesString(&c, &c.program_name, python);
    if (!PyStatus_Exception(s)) s = PyConfig_SetBytesString(&c, &c.executable, python);
    if (!PyStatus_Exception(s)) s = PyConfig_SetBytesArgv(&c, argc, argv);
    if (!PyStatus_Exception(s)) s = PyConfig_SetBytesString(&c, &c.run_module, "spectrumdeck");
    c.parse_argv = 0;
    if (!PyStatus_Exception(s)) s = Py_InitializeFromConfig(&c);
    PyConfig_Clear(&c);
    if (PyStatus_Exception(s)) Py_ExitStatusException(s);
    return Py_RunMain();
}
