int wgse_bwamem3_main(int argc, char *argv[]);

extern "C" __declspec(dllexport) int wgse_mem3_run(int argc, char **argv)
{
    return wgse_bwamem3_main(argc, argv);
}
