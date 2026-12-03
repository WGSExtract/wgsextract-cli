The data files ("UCSC Chain Files") in this directory are property of The
Regents of the University of California, and made available free for
non-commercial use by Independent Researchers and Nonprofit Organizations. Any
other use of UCSC Chain Files requires a commercial license, for which users
should contact genomebrowser@ucsc.edu. As used herein, "Independent
Researcher" means an individual who is autonomous with respect to the
research activities for which he or she uses the UCSC Chain Files (note: such
use does not extend to any use of the UCSC Chain Files at the direction and/or
for the benefit of a for-profit organization); and "Nonprofit
Organization" means a university or other institution of higher education,
or a not-for-profit organization officially recognized or qualified under the
laws of the country in which it is organized or located, or any nonprofit
scientific or educational organization qualified under a federal, state or local
jurisdiction's nonprofit organization statute. Downloading or using UCSC Chain
Files indicates your acceptance of the End User License Agreement (EULA) posted
at "https://genome.ucsc.edu/license/EULA.pdf"; redistribution of UCSC Chain
Files by you must include this README file with these license restrictions, in
the same archive or directory with the chain files.

This directory contains the data files required as input to 
the liftOver utility. This tool -- which requires a Linux 
platform -- allows the mass conversion of coordinates from 
one assembly to another. The executable file for the utility can 
be downloaded from http://hgdownload.soe.ucsc.edu/admin/exe/

The file names reflect the assembly conversion data contained within
in the format <db1>To<db2>.over.chain.gz. For example, a file named 
hg18Tohg19.zip file contains the liftOver data needed to convert hg18 
(Human Build 36) coordinates to hg19 (Human Build GRCh37). If no file is 
available for the assembly in which you're interested, please send a 
request to the genome mailing list (genome@soe.ucsc.edu) and we will 
attempt to provide you with one.

----------------------------------------------------
To download a large file or multiple files from this directory, we recommend 
that you use ftp rather than downloading the files via our website. To do so: 
    ftp hgdownload.soe.ucsc.edu 
    user name: anonymous
    password: <your email address>
    go to the directory goldenPath/hg18/liftOver

To download multiple files from the UNIX command line, use the "mget" command. 
    mget <filename1> <filename2> ...
    - or -
    mget -a (to download all the files in the directory) 
Use the "prompt" command to toggle the interactive mode if you do not want 
to be prompted for each file that you download.

-------------------------------------------------------
Please refer to the credits page 
(http://genome.ucsc.edu/goldenPath/credits.html) for guidelines and
restrictions regarding data use for these assemblies. 


