package com.acquiring.simulator.console;

/** Validated position and page size for one independent GET. */
record ConsoleHistoryQuery(long afterSequence, int limit) { }
