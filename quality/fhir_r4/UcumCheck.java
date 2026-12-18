import java.io.InputStream;

import org.fhir.ucum.UcumEssenceService;

/**
 * Says whether each code is valid UCUM, with the UCUM library and the ucum-essence.xml that the HL7 validator jar
 * ships, offline.
 *
 * java -cp validator_cli.jar quality/fhir_r4/UcumCheck.java CODE [CODE...]
 *
 * Prints the essence's version, then one line per code: "valid", a tab and the code; or "invalid", a tab, the code, a
 * tab and the library's reason. Which side each code must be on is quality/fhir_hl7.py's to judge, so that judgement
 * has tests that need no Java. Exits 2 when it cannot answer.
 */
public class UcumCheck {
    public static void main(String[] args) throws Exception {
        if (args.length == 0) {
            System.err.println("usage: UcumCheck CODE [CODE...]");
            System.exit(2);
        }
        UcumEssenceService ucum;
        try (InputStream essence = UcumCheck.class.getClassLoader().getResourceAsStream("ucum-essence.xml")) {
            if (essence == null) {
                System.err.println("ucum-essence.xml is not on the class path; pass the HL7 validator jar with -cp");
                System.exit(2);
                return;
            }
            ucum = new UcumEssenceService(essence);
        }
        System.out.println("UCUM essence version " + ucum.ucumIdentification().getVersion());
        for (String code : args) {
            String problem = ucum.validate(code);
            System.out.println(problem == null ? "valid\t" + code : "invalid\t" + code + "\t" + problem);
        }
    }
}
